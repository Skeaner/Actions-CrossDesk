#!/usr/bin/env python3
"""Patch CrossDesk to actively monitor LAN (IP direct) device online status.

Usage:
    python3 scripts/patch_crossdesk_lan_presence.py [crossdesk_dir]

By default, modifies `crossdesk`.
Exits with status 1 if any required anchor pattern fails to match or
post-patch verification fails.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys


class PatchError(RuntimeError):
    """Raised when a required source anchor cannot be matched safely."""


LAN_PRESENCE_MONITOR_H = r"""/*
 * CrossDesk LAN (IP direct) real-time presence monitor.
 * Probes remote CrossDesk LAN endpoints via TCP + TLS 1.3 handshake and
 * verifies the self-signed CrossDesk LAN X.509 certificate, then closes
 * before HTTP/WebSocket upgrade so the remote host never creates a Session
 * or triggers authentication rate limits.
 */

#ifndef _LAN_PRESENCE_MONITOR_H_
#define _LAN_PRESENCE_MONITOR_H_

#include <memory>
#include <optional>
#include <string>
#include <vector>

namespace crossdesk::lan {

class PresenceMonitor {
 public:
  struct Target {
    std::string id;
    std::string address;
    unsigned port = 52888;
    std::string expected_fingerprint;
    bool connected = false;
  };

  PresenceMonitor();
  ~PresenceMonitor();
  PresenceMonitor(const PresenceMonitor&) = delete;
  PresenceMonitor& operator=(const PresenceMonitor&) = delete;

  // Called from the UI thread. When active == false, periodic sweeps pause.
  void UpdateTargets(std::vector<Target> targets, bool active);
  void TriggerRefresh();
  void Stop();

  // Thread-safe O(1) lookups for UI rendering.
  std::optional<bool> GetOnline(const std::string& id) const;
  bool IsOnline(const std::string& id) const;

 private:
  struct Impl;
  std::shared_ptr<Impl> impl_;
};

}  // namespace crossdesk::lan

#endif
"""


LAN_PRESENCE_MONITOR_CPP = r"""#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#endif

#include "lan_presence_monitor.h"

#include "lan_identity.h"

#include <openssl/x509.h>
#include <openssl/x509v3.h>

#include <asio/io_context.hpp>
#include <asio/ip/tcp.hpp>
#include <asio/post.hpp>
#include <asio/ssl.hpp>
#include <asio/steady_timer.hpp>
#include <asio/thread_pool.hpp>

#include "lan_mdns.h"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <deque>
#include <functional>
#include <map>
#include <mutex>
#include <set>
#include <string_view>
#include <thread>
#include <unordered_map>
#include <utility>

namespace crossdesk::lan {
namespace {

using Clock = std::chrono::steady_clock;
using Error = asio::error_code;

constexpr auto kSweepInterval = std::chrono::seconds(15);
constexpr auto kTargetTimeout = std::chrono::milliseconds(2500);
constexpr auto kStaggerDelay = std::chrono::milliseconds(250);
constexpr auto kTimeoutRetryDelay = std::chrono::milliseconds(500);
constexpr auto kDnsCacheTtl = std::chrono::seconds(20);
constexpr auto kMaxCacheAge = std::chrono::seconds(60);
constexpr size_t kMaxTargets = 64;
constexpr size_t kMaxConcurrentProbes = 6;
constexpr size_t kMaxCandidatesPerTarget = 4;
constexpr size_t kMaxConcurrentCandidates = 2;

bool TargetsEqual(const std::vector<PresenceMonitor::Target>& a,
                  const std::vector<PresenceMonitor::Target>& b) {
  if (a.size() != b.size()) return false;
  for (size_t i = 0; i < a.size(); ++i) {
    if (a[i].id != b[i].id || a[i].address != b[i].address ||
        a[i].port != b[i].port ||
        a[i].expected_fingerprint != b[i].expected_fingerprint ||
        a[i].connected != b[i].connected) {
      return false;
    }
  }
  return true;
}

bool HasNewOrDisconnectedTarget(
    const std::vector<PresenceMonitor::Target>& previous,
    const std::vector<PresenceMonitor::Target>& next) {
  for (const auto& candidate : next) {
    const auto it = std::find_if(
        previous.begin(), previous.end(), [&](const auto& existing) {
          return existing.id == candidate.id &&
                 existing.address == candidate.address &&
                 existing.port == candidate.port;
        });
    if (it == previous.end()) return true;
    if (it->connected && !candidate.connected) return true;
  }
  return false;
}

// Verify self-signed CrossDesk LAN X.509 server certificate without depending
// on Roughtime network clock readiness so air-gapped LANs and startup probes
// work immediately.
bool VerifyProbeCertificate(X509* cert,
                            const std::string& expected_fingerprint) {
  if (!cert || !X509_get0_pubkey(cert)) return false;
  if (X509_verify(cert, X509_get0_pubkey(cert)) != 1) return false;
  if (X509_check_purpose(cert, X509_PURPOSE_SSL_SERVER, 0) != 1) return false;
  if ((X509_get_key_usage(cert) & KU_DIGITAL_SIGNATURE) == 0) return false;
  if (!expected_fingerprint.empty() &&
      CertificateFingerprint(cert) == expected_fingerprint) {
    return true;
  }
  auto* subject = X509_get_subject_name(cert);
  if (!subject) return false;
  char common_name[64]{};
  const int length = X509_NAME_get_text_by_NID(
      subject, NID_commonName, common_name,
      static_cast<int>(sizeof(common_name)));
  return length > 0 &&
         std::string_view(common_name, static_cast<size_t>(length)) ==
             "CrossDesk LAN";
}

std::shared_ptr<asio::ssl::context> MakeProbeTlsContext(
    const std::string& expected_fingerprint) {
  auto context =
      std::make_shared<asio::ssl::context>(asio::ssl::context::tls_client);
  if (SSL_CTX_set_min_proto_version(context->native_handle(), TLS1_3_VERSION) !=
          1 ||
      SSL_CTX_set_max_early_data(context->native_handle(), 0) != 1) {
    return nullptr;
  }
  SSL_CTX_set_options(context->native_handle(), SSL_OP_NO_COMPRESSION);
  SSL_CTX_set_session_cache_mode(context->native_handle(), SSL_SESS_CACHE_OFF);
  context->set_verify_mode(asio::ssl::verify_peer);
  context->set_verify_callback(
      [expected_fingerprint](bool, asio::ssl::verify_context& verification) {
        X509_STORE_CTX* store = verification.native_handle();
        if (!store || X509_STORE_CTX_get_error_depth(store) != 0) return false;
        X509* cert = X509_STORE_CTX_get_current_cert(store);
        return VerifyProbeCertificate(cert, expected_fingerprint);
      });
  return context;
}

std::vector<asio::ip::address> InterleaveAddresses(
    const std::vector<asio::ip::address>& raw) {
  std::deque<asio::ip::address> families[2];
  std::set<std::string> seen;
  int first_family = 0;
  for (const auto& address : raw) {
    if (address.is_v6() && address.to_v6().is_v4_mapped()) continue;
    const std::string key = address.to_string();
    if (!seen.insert(key).second) continue;
    const int family = address.is_v6() ? 1 : 0;
    if (families[0].empty() && families[1].empty()) first_family = family;
    families[family].push_back(address);
  }
  std::vector<asio::ip::address> ordered;
  ordered.reserve(kMaxCandidatesPerTarget);
  int current = first_family;
  while ((!families[0].empty() || !families[1].empty()) &&
         ordered.size() < kMaxCandidatesPerTarget) {
    auto& queue = families[current];
    if (!queue.empty()) {
      ordered.push_back(queue.front());
      queue.pop_front();
    }
    current = 1 - current;
  }
  return ordered;
}

bool IsHardConnectFailure(const Error& error) {
  if (!error) return false;
  return error == asio::error::connection_refused ||
         error == asio::error::host_unreachable ||
         error == asio::error::network_unreachable ||
         error == asio::error::connection_reset ||
         error == asio::error::connection_aborted ||
         error == asio::error::eof;
}

// Detached non-blocking DNS resolver mirroring lan_transport.cpp's NameLookup
// so Stop() never blocks on a slow OS getaddrinfo() call.
struct AsyncDnsLookup {
  std::mutex mutex;
  std::function<void(std::vector<asio::ip::address>)> deliver;

  void Cancel() {
    std::lock_guard<std::mutex> lock(mutex);
    deliver = {};
  }

  static bool Start(std::shared_ptr<AsyncDnsLookup> lookup, std::string host) {
    static asio::thread_pool workers(2);
    static std::atomic<unsigned> pending{0};
    if (pending.fetch_add(1) >= 16) {
      --pending;
      return false;
    }
    asio::post(workers, [lookup = std::move(lookup), host = std::move(host)] {
      {
        std::lock_guard<std::mutex> lock(lookup->mutex);
        if (!lookup->deliver) {
          --pending;
          return;
        }
      }
      asio::io_context io;
      asio::ip::tcp::resolver resolver(io);
      Error error;
      auto results = resolver.resolve(
          host + ".", "0", asio::ip::tcp::resolver::numeric_service, error);
      std::vector<asio::ip::address> addresses;
      if (!error) {
        for (const auto& entry : results) {
          addresses.push_back(entry.endpoint().address());
        }
      }
      --pending;
      std::lock_guard<std::mutex> lock(lookup->mutex);
      if (lookup->deliver) lookup->deliver(std::move(addresses));
    });
    return true;
  }
};

}  // namespace

struct PresenceMonitor::Impl : std::enable_shared_from_this<Impl> {
  struct Entry {
    bool online = false;
    Clock::time_point updated_at{};
  };

  struct DnsCacheEntry {
    std::vector<asio::ip::address> addresses;
    Clock::time_point expires_at{};
  };

  struct PendingDns {
    std::shared_ptr<AsyncDnsLookup> lookup;
    std::vector<std::function<void(const std::vector<asio::ip::address>&)>>
        waiters;
  };

  struct CandidateAttempt {
    std::shared_ptr<asio::ssl::context> tls_context;
    std::unique_ptr<asio::ssl::stream<asio::ip::tcp::socket>> stream;
    bool finished = false;
  };

  struct TargetProbe {
    explicit TargetProbe(asio::io_context& io_ctx, Target t, bool retry)
        : target(std::move(t)),
          is_retry(retry),
          deadline(io_ctx),
          stagger(io_ctx) {}

    Target target;
    bool is_retry = false;
    bool finished = false;
    bool saw_hard_failure = false;
    bool waiting_dns = false;
    bool waiting_mdns = false;
    bool local_name = false;
    std::string normalized_host;
    unsigned normalized_port = 0;
    asio::steady_timer deadline;
    asio::steady_timer stagger;
    std::function<void()> cancel_mdns;
    std::deque<asio::ip::address> remaining;
    std::map<uint64_t, std::shared_ptr<CandidateAttempt>> attempts;
    uint64_t next_attempt_id = 1;
  };

  enum class ProbeOutcome { Online, RefusedOrInvalid, Timeout };

  asio::io_context io;
  asio::executor_work_guard<asio::io_context::executor_type> work{
      io.get_executor()};
  asio::steady_timer sweep_timer{io};
  std::thread thread;
  std::atomic<bool> stopping{false};

  mutable std::mutex state_mutex;
  std::unordered_map<std::string, Entry> entries;

  // Accessed only on the IO thread.
  bool active = false;
  std::vector<Target> targets;
  std::deque<Target> queue;
  std::map<std::string, std::shared_ptr<TargetProbe>> active_probes;
  std::map<std::string, std::shared_ptr<asio::steady_timer>> retry_timers;
  std::unordered_map<std::string, DnsCacheEntry> dns_cache;
  std::unordered_map<std::string, PendingDns> pending_dns;

  void Start() {
    thread = std::thread([this] { io.run(); });
  }

  void Stop() {
    if (stopping.exchange(true)) return;
    asio::post(io, [self = shared_from_this()] {
      self->sweep_timer.cancel();
      for (auto& [_, timer] : self->retry_timers) timer->cancel();
      self->retry_timers.clear();
      for (auto& [_, dns] : self->pending_dns) {
        if (dns.lookup) dns.lookup->Cancel();
      }
      self->pending_dns.clear();
      std::vector<std::shared_ptr<TargetProbe>> running;
      running.reserve(self->active_probes.size());
      for (auto& [_, probe] : self->active_probes) running.push_back(probe);
      for (auto& probe : running) self->CancelProbe(probe);
      self->active_probes.clear();
      self->queue.clear();
      self->work.reset();
    });
    if (thread.joinable()) thread.join();
  }

  void SetEntry(const std::string& id, bool online, Clock::time_point now) {
    std::lock_guard<std::mutex> lock(state_mutex);
    entries[id] = {online, now};
  }

  bool WasOnline(const std::string& id, Clock::time_point now) const {
    std::lock_guard<std::mutex> lock(state_mutex);
    const auto it = entries.find(id);
    if (it == entries.end()) return false;
    return it->second.online && (now - it->second.updated_at) < kMaxCacheAge;
  }

  void PruneRemovedEntries() {
    std::set<std::string> keep;
    for (const auto& t : targets) keep.insert(t.id);
    std::lock_guard<std::mutex> lock(state_mutex);
    for (auto it = entries.begin(); it != entries.end();) {
      if (keep.count(it->first) == 0)
        it = entries.erase(it);
      else
        ++it;
    }
  }

  void ScheduleNextSweep() {
    if (stopping || !active) return;
    sweep_timer.expires_after(kSweepInterval);
    sweep_timer.async_wait([weak = weak_from_this()](const Error& error) {
      auto self = weak.lock();
      if (!self || error || self->stopping || !self->active) return;
      self->StartSweep();
    });
  }

  void StartSweep() {
    if (stopping || !active) return;
    sweep_timer.cancel();
    const auto now = Clock::now();
    for (const auto& target : targets) {
      if (target.connected) {
        SetEntry(target.id, true, now);
        continue;
      }
      if (active_probes.count(target.id) != 0 ||
          retry_timers.count(target.id) != 0) {
        continue;
      }
      const bool already_queued = std::any_of(
          queue.begin(), queue.end(),
          [&](const Target& queued) { return queued.id == target.id; });
      if (!already_queued) queue.push_back(target);
    }
    PumpQueue();
    ScheduleNextSweep();
  }

  void PumpQueue() {
    if (stopping || !active) return;
    while (active_probes.size() < kMaxConcurrentProbes && !queue.empty()) {
      Target next = std::move(queue.front());
      queue.pop_front();
      if (next.connected) {
        SetEntry(next.id, true, Clock::now());
        continue;
      }
      if (active_probes.count(next.id) != 0) continue;
      StartProbe(std::move(next), false);
    }
  }

  void CloseAttemptSocket(const std::shared_ptr<CandidateAttempt>& attempt) {
    if (!attempt || !attempt->stream) return;
    Error ignored;
    auto& sock = attempt->stream->lowest_layer();
    sock.cancel(ignored);
    sock.shutdown(asio::ip::tcp::socket::shutdown_both, ignored);
    sock.close(ignored);
  }

  void CancelProbe(const std::shared_ptr<TargetProbe>& probe) {
    if (!probe || probe->finished) return;
    probe->finished = true;
    probe->deadline.cancel();
    probe->stagger.cancel();
    if (probe->cancel_mdns) {
      auto cancel = std::exchange(probe->cancel_mdns, {});
      cancel();
    }
    for (auto& [_, attempt] : probe->attempts) {
      attempt->finished = true;
      CloseAttemptSocket(attempt);
    }
    probe->attempts.clear();
  }

  void FinishProbe(const std::shared_ptr<TargetProbe>& probe,
                   ProbeOutcome outcome) {
    if (!probe || probe->finished) return;
    CancelProbe(probe);
    active_probes.erase(probe->target.id);
    if (stopping) return;

    const auto now = Clock::now();
    if (outcome == ProbeOutcome::Online) {
      SetEntry(probe->target.id, true, now);
    } else if (outcome == ProbeOutcome::Timeout && !probe->is_retry && active &&
               WasOnline(probe->target.id, now)) {
      // Avoid flapping online -> offline on a single transient timeout.
      auto timer = std::make_shared<asio::steady_timer>(io, kTimeoutRetryDelay);
      retry_timers[probe->target.id] = timer;
      Target retry_target = probe->target;
      timer->async_wait([weak = weak_from_this(),
                         target = std::move(retry_target)](const Error& error) {
        auto self = weak.lock();
        if (!self) return;
        self->retry_timers.erase(target.id);
        if (error || self->stopping || !self->active) return;
        const bool still_tracked = std::any_of(
            self->targets.begin(), self->targets.end(),
            [&](const Target& t) { return t.id == target.id; });
        if (!still_tracked) return;
        if (self->active_probes.count(target.id) == 0) {
          self->StartProbe(target, true);
        }
      });
    } else {
      SetEntry(probe->target.id, false, now);
    }
    PumpQueue();
  }

  void StartProbe(Target target, bool is_retry) {
    DialEndpoint parsed;
    try {
      parsed = ParseDialEndpoint(target.address, target.port);
    } catch (...) {
      SetEntry(target.id, false, Clock::now());
      return;
    }

    auto probe = std::make_shared<TargetProbe>(io, std::move(target), is_retry);
    probe->normalized_host = parsed.host;
    probe->normalized_port = parsed.port;
    probe->local_name =
        parsed.kind == DialEndpoint::DnsName && parsed.host.size() > 6 &&
        parsed.host.compare(parsed.host.size() - 6, 6, ".local") == 0;
    active_probes[probe->target.id] = probe;

    probe->deadline.expires_after(kTargetTimeout);
    probe->deadline.async_wait(
        [weak = weak_from_this(), probe](const Error& error) {
          auto self = weak.lock();
          if (!self || error || probe->finished) return;
          self->FinishProbe(probe, probe->saw_hard_failure
                                       ? ProbeOutcome::RefusedOrInvalid
                                       : ProbeOutcome::Timeout);
        });

    if (parsed.kind == DialEndpoint::IpLiteral) {
      Error address_error;
      const auto ip = asio::ip::make_address(parsed.host, address_error);
      if (address_error) {
        FinishProbe(probe, ProbeOutcome::RefusedOrInvalid);
        return;
      }
      probe->remaining.push_back(ip);
      PumpProbeCandidates(probe);
      return;
    }

    const auto now = Clock::now();
    const auto cached = dns_cache.find(parsed.host);
    if (cached != dns_cache.end() && cached->second.expires_at > now) {
      for (const auto& ip : cached->second.addresses) {
        probe->remaining.push_back(ip);
      }
      if (!probe->remaining.empty()) {
        PumpProbeCandidates(probe);
      } else if (kUseMulticastFallback && probe->local_name) {
        StartMdnsFallback(probe);
      } else {
        FinishProbe(probe, ProbeOutcome::Timeout);
      }
      return;
    }

    probe->waiting_dns = true;
    auto& pending = pending_dns[parsed.host];
    pending.waiters.push_back(
        [weak = weak_from_this(),
         probe](const std::vector<asio::ip::address>& addresses) {
          auto self = weak.lock();
          if (!self || probe->finished) return;
          probe->waiting_dns = false;
          for (const auto& ip : addresses) probe->remaining.push_back(ip);
          if (probe->remaining.empty() && kUseMulticastFallback &&
              probe->local_name) {
            self->StartMdnsFallback(probe);
            return;
          }
          self->PumpProbeCandidates(probe);
        });
    if (!pending.lookup) {
      auto lookup = std::make_shared<AsyncDnsLookup>();
      pending.lookup = lookup;
      const std::string host = parsed.host;
      lookup->deliver = [weak = weak_from_this(),
                         host](std::vector<asio::ip::address> raw) {
        auto self = weak.lock();
        if (!self) return;
        asio::post(self->io, [self, host, raw = std::move(raw)]() mutable {
          if (self->stopping) return;
          auto ordered = InterleaveAddresses(raw);
          self->dns_cache[host] = {ordered, Clock::now() + kDnsCacheTtl};
          auto it = self->pending_dns.find(host);
          if (it == self->pending_dns.end()) return;
          auto waiters = std::move(it->second.waiters);
          self->pending_dns.erase(it);
          for (auto& waiter : waiters) waiter(ordered);
        });
      };
      if (!AsyncDnsLookup::Start(lookup, host)) {
        auto it = pending_dns.find(host);
        if (it != pending_dns.end()) {
          auto waiters = std::move(it->second.waiters);
          pending_dns.erase(it);
          const std::vector<asio::ip::address> empty;
          for (auto& waiter : waiters) waiter(empty);
        }
      }
    }
  }

  void StartMdnsFallback(const std::shared_ptr<TargetProbe>& probe) {
    if (probe->finished || probe->waiting_mdns) return;
    probe->waiting_mdns = true;
    probe->cancel_mdns = QueryLocalName(
        io, probe->normalized_host,
        [weak = weak_from_this(), probe](
            std::vector<asio::ip::address> addresses, bool complete) {
          auto self = weak.lock();
          if (!self || probe->finished) return;
          if (complete) probe->waiting_mdns = false;
          for (const auto& ip : InterleaveAddresses(addresses)) {
            if (std::find(probe->remaining.begin(), probe->remaining.end(),
                          ip) == probe->remaining.end()) {
              probe->remaining.push_back(ip);
            }
          }
          self->PumpProbeCandidates(probe);
        });
  }

  void PumpProbeCandidates(const std::shared_ptr<TargetProbe>& probe) {
    if (stopping || probe->finished) return;
    if (probe->remaining.empty()) {
      if (probe->attempts.empty() && !probe->waiting_dns &&
          !probe->waiting_mdns) {
        FinishProbe(probe, probe->saw_hard_failure
                               ? ProbeOutcome::RefusedOrInvalid
                               : ProbeOutcome::Timeout);
      }
      return;
    }
    if (probe->attempts.size() >= kMaxConcurrentCandidates) return;

    const auto ip = probe->remaining.front();
    probe->remaining.pop_front();
    LaunchCandidate(probe, ip);

    if (!probe->remaining.empty() &&
        probe->attempts.size() < kMaxConcurrentCandidates) {
      probe->stagger.expires_after(kStaggerDelay);
      probe->stagger.async_wait(
          [weak = weak_from_this(), probe](const Error& error) {
            auto self = weak.lock();
            if (!self || error || probe->finished) return;
            self->PumpProbeCandidates(probe);
          });
    }
  }

  void LaunchCandidate(const std::shared_ptr<TargetProbe>& probe,
                       const asio::ip::address& ip) {
    auto tls_context = MakeProbeTlsContext(probe->target.expected_fingerprint);
    if (!tls_context) {
      FinishProbe(probe, ProbeOutcome::RefusedOrInvalid);
      return;
    }
    auto attempt = std::make_shared<CandidateAttempt>();
    attempt->tls_context = std::move(tls_context);
    attempt->stream = std::make_unique<asio::ssl::stream<asio::ip::tcp::socket>>(
        io, *attempt->tls_context);
    const uint64_t attempt_id = probe->next_attempt_id++;
    probe->attempts[attempt_id] = attempt;

    const asio::ip::tcp::endpoint endpoint(
        ip, static_cast<unsigned short>(probe->normalized_port));
    attempt->stream->lowest_layer().async_connect(
        endpoint, [weak = weak_from_this(), probe, attempt,
                   attempt_id](const Error& connect_error) {
          auto self = weak.lock();
          if (!self || probe->finished || attempt->finished) return;
          if (connect_error) {
            if (IsHardConnectFailure(connect_error)) {
              probe->saw_hard_failure = true;
            }
            attempt->finished = true;
            self->CloseAttemptSocket(attempt);
            probe->attempts.erase(attempt_id);
            self->PumpProbeCandidates(probe);
            return;
          }
          attempt->stream->async_handshake(
              asio::ssl::stream_base::client,
              [weak = self->weak_from_this(), probe, attempt,
               attempt_id](const Error& handshake_error) {
                auto inner = weak.lock();
                if (!inner || probe->finished || attempt->finished) return;
                attempt->finished = true;
                inner->CloseAttemptSocket(attempt);
                probe->attempts.erase(attempt_id);
                if (!handshake_error) {
                  inner->FinishProbe(probe, ProbeOutcome::Online);
                  return;
                }
                if (handshake_error != asio::error::operation_aborted &&
                    handshake_error != asio::error::timed_out) {
                  probe->saw_hard_failure = true;
                }
                inner->PumpProbeCandidates(probe);
              });
        });
  }
};

PresenceMonitor::PresenceMonitor() : impl_(std::make_shared<Impl>()) {
  impl_->Start();
}

PresenceMonitor::~PresenceMonitor() { Stop(); }

void PresenceMonitor::UpdateTargets(std::vector<Target> targets, bool active) {
  if (!impl_ || impl_->stopping) return;
  if (targets.size() > kMaxTargets) targets.resize(kMaxTargets);
  asio::post(impl_->io, [impl = impl_, targets = std::move(targets),
                         active]() mutable {
    if (impl->stopping) return;
    const bool became_active = !impl->active && active;
    const bool should_sweep_now =
        HasNewOrDisconnectedTarget(impl->targets, targets);
    const bool list_changed = !TargetsEqual(impl->targets, targets);
    impl->active = active;
    if (list_changed) {
      impl->targets = std::move(targets);
      impl->PruneRemovedEntries();
    }
    const auto now = Clock::now();
    for (const auto& target : impl->targets) {
      if (target.connected) impl->SetEntry(target.id, true, now);
    }
    if (!active) {
      impl->sweep_timer.cancel();
      for (auto& [_, timer] : impl->retry_timers) timer->cancel();
      impl->retry_timers.clear();
      impl->queue.clear();
      return;
    }
    if (became_active || should_sweep_now) {
      impl->StartSweep();
    }
  });
}

void PresenceMonitor::TriggerRefresh() {
  if (!impl_ || impl_->stopping) return;
  asio::post(impl_->io, [impl = impl_] {
    if (impl->stopping || !impl->active) return;
    impl->dns_cache.clear();
    impl->StartSweep();
  });
}

void PresenceMonitor::Stop() {
  if (impl_) impl_->Stop();
}

std::optional<bool> PresenceMonitor::GetOnline(const std::string& id) const {
  if (!impl_) return std::nullopt;
  std::lock_guard<std::mutex> lock(impl_->state_mutex);
  const auto it = impl_->entries.find(id);
  if (it == impl_->entries.end()) return std::nullopt;
  if (Clock::now() - it->second.updated_at >= kMaxCacheAge) return std::nullopt;
  return it->second.online;
}

bool PresenceMonitor::IsOnline(const std::string& id) const {
  return GetOnline(id).value_or(false);
}

}  // namespace crossdesk::lan
"""


def read_text_preserve_eol(path: Path) -> tuple[str, str]:
    if not path.is_file():
        raise PatchError(f"Target file not found: {path}")
    raw = path.read_bytes()
    eol = "\r\n" if b"\r\n" in raw else "\n"
    text = raw.decode("utf-8").replace("\r\n", "\n")
    return text, eol


def write_text_preserve_eol(path: Path, text: str, eol: str) -> None:
    normalized = text.replace("\r\n", "\n")
    if eol == "\r\n":
        normalized = normalized.replace("\n", "\r\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(normalized.encode("utf-8"))


def replace_exact_once(
    text: str,
    pattern: str,
    replacement: str,
    *,
    description: str,
    path: Path,
) -> str:
    matches = list(re.finditer(pattern, text, flags=re.MULTILINE))
    if len(matches) != 1:
        raise PatchError(
            f"[{path}] Expected exactly 1 match for {description}, found {len(matches)}."
        )
    updated, count = re.subn(
        pattern, lambda _: replacement, text, count=1, flags=re.MULTILINE
    )
    if count != 1 or updated == text:
        raise PatchError(
            f"[{path}] Replacement for {description} did not modify the file."
        )
    return updated


def assert_contains(
    text: str, needles: list[str], *, path: Path, description: str
) -> None:
    missing = [needle for needle in needles if needle not in text]
    if missing:
        raise PatchError(
            f"[{path}] Post-patch verification failed for {description}; missing: {missing}"
        )


def write_presence_monitor_files(crossdesk_dir: Path) -> list[Path]:
    lan_dir = crossdesk_dir / "apps/desktop/src/network/lan"
    if not lan_dir.is_dir():
        raise PatchError(f"LAN source directory not found: {lan_dir}")
    header_path = lan_dir / "lan_presence_monitor.h"
    source_path = lan_dir / "lan_presence_monitor.cpp"
    if header_path.exists() or source_path.exists():
        raise PatchError(
            f"LAN presence monitor files already exist in {lan_dir}; refusing to overwrite silently."
        )
    write_text_preserve_eol(header_path, LAN_PRESENCE_MONITOR_H, "\n")
    write_text_preserve_eol(source_path, LAN_PRESENCE_MONITOR_CPP, "\n")
    print(f"[OK] Created {header_path}")
    print(f"[OK] Created {source_path}")
    return [header_path, source_path]


def patch_gui_runtime_h(crossdesk_dir: Path) -> Path:
    path = crossdesk_dir / "apps/desktop/src/gui/runtime/gui_runtime.h"
    text, eol = read_text_preserve_eol(path)

    updated = replace_exact_once(
        text,
        r'^#include "network/lan/lan_session_manager\.h"$',
        '#include "network/lan/lan_presence_monitor.h"\n'
        '#include "network/lan/lan_session_manager.h"',
        description="include lan_presence_monitor.h in gui_runtime.h",
        path=path,
    )
    updated = replace_exact_once(
        updated,
        r"^(?P<indent>[ \t]*)std::unique_ptr<lan::SessionManager> lan_;$",
        "  std::unique_ptr<lan::SessionManager> lan_;\n"
        "  std::unique_ptr<lan::PresenceMonitor> lan_presence_;\n"
        "  std::chrono::steady_clock::time_point next_lan_presence_sync_{};\n"
        "  bool last_lan_presence_active_ = false;",
        description="add lan_presence_ monitor state to GuiRuntime",
        path=path,
    )
    assert_contains(
        updated,
        [
            '#include "network/lan/lan_presence_monitor.h"',
            "std::unique_ptr<lan::PresenceMonitor> lan_presence_;",
            "next_lan_presence_sync_{}",
        ],
        path=path,
        description="GuiRuntime LAN presence monitor declarations",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path}")
    return path


def patch_lan_runtime_cpp(crossdesk_dir: Path) -> Path:
    path = crossdesk_dir / "apps/desktop/src/gui/runtime/lan_runtime.cpp"
    text, eol = read_text_preserve_eol(path)

    updated = replace_exact_once(
        text,
        r"(?P<indent>[ \t]*)\} else if \(auto props = FindRemoteSession\(session->key\)\)\n"
        r"[ \t]*CloseRemoteSession\(props\);",
        "    } else if (auto props = FindRemoteSession(session->key)) {\n"
        "      CloseRemoteSession(props);\n"
        "      next_lan_presence_sync_ = {};\n"
        "      if (lan_presence_) lan_presence_->TriggerRefresh();\n"
        "    }",
        description="trigger LAN presence refresh when outgoing LAN session closes",
        path=path,
    )
    updated = replace_exact_once(
        updated,
        r"^(?P<indent>[ \t]*)if \(lan_\) lan_->Stop\(\);$",
        "  if (lan_presence_) lan_presence_->Stop();\n"
        "  if (lan_) lan_->Stop();",
        description="stop lan_presence_ in GuiRuntime::BeginShutdown",
        path=path,
    )
    assert_contains(
        updated,
        [
            "if (lan_presence_) lan_presence_->TriggerRefresh();",
            "if (lan_presence_) lan_presence_->Stop();",
        ],
        path=path,
        description="GuiRuntime LAN presence lifecycle hooks",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path}")
    return path


def patch_gui_application_cpp(crossdesk_dir: Path) -> Path:
    path = crossdesk_dir / "apps/desktop/src/gui/application/gui_application.cpp"
    text, eol = read_text_preserve_eol(path)

    # 1. Force LAN target re-sync whenever recent_connections_ reloads.
    updated = replace_exact_once(
        text,
        r"^(?P<indent>[ \t]*)if \(was_reloading_recent_connections && !reload_recent_connections_\) \{\n"
        r"[ \t]*ui_->recent_model_signature\.clear\(\);\n"
        r"[ \t]*ui_->recent_preview_images\.clear\(\);\n"
        r"[ \t]*\}$",
        "  if (was_reloading_recent_connections && !reload_recent_connections_) {\n"
        "    ui_->recent_model_signature.clear();\n"
        "    ui_->recent_preview_images.clear();\n"
        "    next_lan_presence_sync_ = {};\n"
        "  }",
        description="reset LAN presence sync throttle on recent connections reload",
        path=path,
    )

    # 2. Sync LAN presence monitor targets and use live LAN presence in SyncMainWindow.
    sync_block_pattern = (
        r"(?P<indent>[ \t]*)const auto card_state = \[this\]\(const std::string& id\) \{\n"
        r"[ \t]*const auto props = FindRemoteSession\(id\);\n"
        r"[ \t]*const bool connected = props && props->connection_status_ == MiniRtcConnectionConnected &&\n"
        r"[ \t]*!props->closing_;\n"
        r"[ \t]*return std::array<bool, 3>\{connected, connected && props->FilesOnly\(\),\n"
        r"[ \t]*props && !props->closing_ && props->view_only_\};\n"
        r"[ \t]*\};"
    )
    sync_block_replacement = (
        "  const auto card_state = [this](const std::string& id) {\n"
        "    const auto props = FindRemoteSession(id);\n"
        "    const bool connected = props && props->connection_status_ == MiniRtcConnectionConnected &&\n"
        "                           !props->closing_;\n"
        "    return std::array<bool, 3>{connected, connected && props->FilesOnly(),\n"
        "                               props && !props->closing_ && props->view_only_};\n"
        "  };\n"
        "  if (!unattended_host_ && !stopping_) {\n"
        "    const bool main_visible =\n"
        "        ui_->main->window().is_visible() && !ui_->main->window().is_minimized();\n"
        "    const bool wall_visible =\n"
        "        ui_->wall->window().is_visible() && !ui_->wall->window().is_minimized();\n"
        "    const bool lan_presence_active =\n"
        "        (main_visible && lan_mode && !incoming) || wall_visible;\n"
        "    const auto presence_now = std::chrono::steady_clock::now();\n"
        "    if (lan_presence_active != last_lan_presence_active_ ||\n"
        "        (lan_presence_active && presence_now >= next_lan_presence_sync_)) {\n"
        "      last_lan_presence_active_ = lan_presence_active;\n"
        "      next_lan_presence_sync_ = presence_now + 1s;\n"
        "      if (lan_presence_active && !lan_presence_) {\n"
        "        lan_presence_ = std::make_unique<lan::PresenceMonitor>();\n"
        "      }\n"
        "      if (lan_presence_) {\n"
        "        std::vector<lan::PresenceMonitor::Target> probe_targets;\n"
        "        if (lan_presence_active) {\n"
        "          std::set<std::string> seen_targets;\n"
        "          const bool include_recent =\n"
        "              (main_visible && lan_mode && !incoming) ||\n"
        "              (wall_visible && ui_->wall->get_gallery_importing());\n"
        "          if (include_recent) {\n"
        "            for (const auto& [_, recent] : recent_connections_) {\n"
        "              if (!recent.controller_id.empty() || recent.lan.address.empty()) continue;\n"
        "              if (!seen_targets.insert(recent.remote_id).second) continue;\n"
        "              probe_targets.push_back({\n"
        "                  recent.remote_id,\n"
        "                  recent.lan.address,\n"
        "                  recent.lan.port,\n"
        "                  recent.lan.fingerprint,\n"
        "                  card_state(recent.remote_id)[0],\n"
        "              });\n"
        "            }\n"
        "          }\n"
        "          if (wall_visible) {\n"
        "            for (const auto& [wall_id, endpoint_text] : ui_->gallery.lan_endpoints) {\n"
        "              if (!seen_targets.insert(wall_id).second) continue;\n"
        "              try {\n"
        "                const auto [host, port] = lan::ParseEndpoint(endpoint_text, 52888);\n"
        "                std::string fingerprint;\n"
        "                for (const auto& [_, recent] : recent_connections_) {\n"
        "                  if (recent.remote_id == wall_id && recent.controller_id.empty()) {\n"
        "                    fingerprint = recent.lan.fingerprint;\n"
        "                    break;\n"
        "                  }\n"
        "                }\n"
        "                probe_targets.push_back({\n"
        "                    wall_id,\n"
        "                    host,\n"
        "                    port,\n"
        "                    std::move(fingerprint),\n"
        "                    card_state(wall_id)[0],\n"
        "                });\n"
        "              } catch (const std::exception&) {\n"
        "              }\n"
        "            }\n"
        "          }\n"
        "        }\n"
        "        lan_presence_->UpdateTargets(std::move(probe_targets), lan_presence_active);\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "  const auto is_recent_online = [&](const Thumbnail::RecentConnection& connection) {\n"
        "    return lan_mode\n"
        "               ? (lan_presence_ && lan_presence_->IsOnline(connection.remote_id))\n"
        "               : device_presence_cache_.IsOnline(connection.remote_id);\n"
        "  };"
    )
    updated = replace_exact_once(
        updated,
        sync_block_pattern,
        sync_block_replacement,
        description="sync LAN presence monitor targets in SyncMainWindow",
        path=path,
    )

    updated = replace_exact_once(
        updated,
        r"(?P<indent>[ \t]*)signature_builder << group_labels\[connection\.remote_id\] << '\\0'\n"
        r"[ \t]*<< device_presence_cache_\.IsOnline\(connection\.remote_id\)\n"
        r"[ \t]*<< '\\0';\n"
        r"[ \t]*for \(const bool flag : card_state\(connection\.remote_id\)\) signature_builder << flag;\n"
        r"[ \t]*signature_builder << '\\n';",
        "    signature_builder << group_labels[connection.remote_id] << '\\0'\n"
        "                      << is_recent_online(connection)\n"
        "                      << '\\0';\n"
        "    for (const bool flag : card_state(connection.remote_id)) signature_builder << flag;\n"
        "    signature_builder << '\\n';",
        description="include live LAN online state in recent_model_signature",
        path=path,
    )

    updated = replace_exact_once(
        updated,
        r"(?P<indent>[ \t]*)item\.online =\n"
        r"[ \t]*!item\.lan && device_presence_cache_\.IsOnline\(connection\.remote_id\);",
        "    item.online = is_recent_online(connection);",
        description="populate item.online from live LAN presence monitor",
        path=path,
    )

    updated = replace_exact_once(
        updated,
        r"(?P<indent>[ \t]*)std::stable_partition\(\n"
        r"[ \t]*model\.begin\(\), model\.end\(\),\n"
        r"[ \t]*\[\]\(const ui::RecentConnection& connection\) \{ return connection\.online; \}\);",
        "  std::stable_partition(\n"
        "      model.begin(), model.end(),\n"
        "      [](const ui::RecentConnection& connection) {\n"
        "        return connection.online || connection.connected;\n"
        "      });",
        description="sort online or connected recent devices first",
        path=path,
    )

    # 3. DeskHub / Gallery import picker initial online state.
    updated = replace_exact_once(
        updated,
        r"(?P<indent>[ \t]*)device\.online = !direct && device_presence_cache_\.IsOnline\(id\);",
        "      device.online = direct\n"
        "          ? (lan_presence_ && lan_presence_->IsOnline(id))\n"
        "          : device_presence_cache_.IsOnline(id);",
        description="use live LAN presence in gallery recent import dialog",
        path=path,
    )

    # 4. DeskHub / Gallery import picker live refresh.
    updated = replace_exact_once(
        updated,
        r"(?P<indent>[ \t]*)const bool online = device\.endpoint\.empty\(\)\n"
        r"[ \t]*\? device_presence_cache_\.IsOnline\(std::string\(device\.id\)\)\n"
        r"[ \t]*: props && props->connection_status_ == MiniRtcConnectionConnected && !props->closing_;",
        "      const bool online = device.endpoint.empty()\n"
        "          ? device_presence_cache_.IsOnline(std::string(device.id))\n"
        "          : ((props && props->connection_status_ == MiniRtcConnectionConnected && !props->closing_) ||\n"
        "             (lan_presence_ && lan_presence_->IsOnline(std::string(device.id))));",
        description="use live LAN presence in gallery import dialog refresh",
        path=path,
    )

    # 5. DeskHub / Gallery wall tiles.
    updated = replace_exact_once(
        updated,
        r"(?P<indent>[ \t]*)const auto online = device_presence_cache_\.GetOnline\(id\);",
        "    const auto online = Thumbnail::IsLanRecordId(id)\n"
        "        ? (lan_presence_ ? lan_presence_->GetOnline(id) : std::nullopt)\n"
        "        : device_presence_cache_.GetOnline(id);",
        description="use live LAN presence in SyncGallery wall tiles",
        path=path,
    )

    assert_contains(
        updated,
        [
            "lan_presence_ = std::make_unique<lan::PresenceMonitor>();",
            "lan_presence_->UpdateTargets(std::move(probe_targets), lan_presence_active);",
            "item.online = is_recent_online(connection);",
            "Thumbnail::IsLanRecordId(id)",
        ],
        path=path,
        description="GuiApplication LAN presence integration",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path}")
    return path


def patch_main_window_slint(crossdesk_dir: Path) -> Path:
    path = crossdesk_dir / "apps/desktop/src/gui/ui/main_window.slint"
    text, eol = read_text_preserve_eol(path)

    # 1. Remove hardcoded `connection.lan ||` so LAN cards reflect actual online state.
    updated = replace_exact_once(
        text,
        r"^(?P<indent>[ \t]*)private property <bool> available: connection\.lan \|\| connection\.online \|\| connection\.connected;$",
        "                        private property <bool> available: connection.online || connection.connected;",
        description="use live online state for LAN recent connection cards",
        path=path,
    )

    # 2. Keep LAN tag on the badge while preserving files-only label and showing online/offline state.
    updated = replace_exact_once(
        updated,
        r'^(?P<indent>[ \t]*)text: connection\.files-only \? GalleryStrings\.texts\[370\] : connection\.lan \? "LAN" : connection-card\.available \? UiStrings\.online : UiStrings\.offline;$',
        '                                        text: connection.files-only\n'
        '                                            ? GalleryStrings.texts[370]\n'
        '                                            : connection.lan\n'
        '                                                ? ("LAN · " + (connection-card.available ? UiStrings.online : UiStrings.offline))\n'
        '                                                : connection-card.available ? UiStrings.online : UiStrings.offline;',
        description="display LAN online/offline label on recent connection card badge",
        path=path,
    )

    # 3. Remove hardcoded `self.recent.lan ||` in hover DetailPopup.
    updated = replace_exact_once(
        updated,
        r"^(?P<indent>[ \t]*)private property <bool> online: root\.gallery-mode \? gallery\.hovered-device\.online : !self\.incoming && \(self\.recent\.online \|\| self\.recent\.lan \|\| self\.recent\.connected\);$",
        "        private property <bool> online: root.gallery-mode ? gallery.hovered-device.online : !self.incoming && (self.recent.online || self.recent.connected);",
        description="use live online state in recent connection hover DetailPopup",
        path=path,
    )

    assert_contains(
        updated,
        [
            "private property <bool> available: connection.online || connection.connected;",
            '"LAN · " + (connection-card.available ? UiStrings.online : UiStrings.offline)',
            "!self.incoming && (self.recent.online || self.recent.connected);",
        ],
        path=path,
        description="Slint UI live LAN presence rendering",
    )
    write_text_preserve_eol(path, updated, eol)
    print(f"[OK] Patched {path}")
    return path


def print_git_diff(crossdesk_dir: Path) -> None:
    targets = [
        "apps/desktop/src/gui/runtime/gui_runtime.h",
        "apps/desktop/src/gui/runtime/lan_runtime.cpp",
        "apps/desktop/src/gui/application/gui_application.cpp",
        "apps/desktop/src/gui/ui/main_window.slint",
    ]
    result = subprocess.run(
        [
            "git",
            "-c",
            "safe.directory=*",
            "-C",
            str(crossdesk_dir),
            "diff",
            "--",
            *targets,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise PatchError(
            f"git diff failed in {crossdesk_dir} (exit {result.returncode}): {result.stderr.strip()}"
        )
    if not result.stdout.strip():
        raise PatchError(
            f"git diff in {crossdesk_dir} is empty; no changes were recorded."
        )
    print("\n============= CrossDesk LAN presence git diff =============\n")
    print(result.stdout)
    print("===========================================================\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Patch CrossDesk for real-time LAN (IP direct) online presence monitoring."
    )
    parser.add_argument(
        "crossdesk_dir",
        nargs="?",
        default="crossdesk",
        help="Path to the CrossDesk checkout (default: crossdesk)",
    )
    args = parser.parse_args()

    crossdesk_dir = Path(args.crossdesk_dir).resolve()
    if not crossdesk_dir.is_dir():
        print(
            f"[ERROR] CrossDesk directory not found: {crossdesk_dir}",
            file=sys.stderr,
        )
        return 1

    try:
        write_presence_monitor_files(crossdesk_dir)
        patch_gui_runtime_h(crossdesk_dir)
        patch_lan_runtime_cpp(crossdesk_dir)
        patch_gui_application_cpp(crossdesk_dir)
        patch_main_window_slint(crossdesk_dir)
        print_git_diff(crossdesk_dir)
    except PatchError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    print(
        "[SUCCESS] CrossDesk LAN real-time presence patch applied and verified."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
