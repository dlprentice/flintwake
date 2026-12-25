/**************************************************************************/
/*  error_pipe.cpp                                                        */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "error_pipe.h"

#include "core/config/engine.h"
#include "core/os/mutex.h"
#include "core/os/os.h"
#include "core/string/ustring.h"

#include <atomic>
#include <cstdio>
#include <cstring>
#include <deque>
#include <string>

#if defined(UNIX_ENABLED) && defined(THREADS_ENABLED) && !defined(WEB_ENABLED)
#define FLINTWAKE_ERROR_PIPE_POSIX 1
#include <cerrno>
#include <chrono>
#include <condition_variable>
#include <csignal>
#include <cstdlib>
#include <fcntl.h>
#include <mutex>
#include <poll.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>
#else
#define FLINTWAKE_ERROR_PIPE_POSIX 0
#endif

namespace {

constexpr size_t MAX_RING_RECORDS = 256;
constexpr size_t MAX_TEXT_FIELD_BYTES = 1024;
constexpr int MAX_BACKTRACES = 4;
constexpr int MAX_FRAMES_PER_BACKTRACE = 12;

struct RingEntry {
	uint64_t seq = 0;
	std::string line;
};

std::atomic<bool> g_fd_enabled{ false };
std::atomic<bool> g_ring_enabled{ false };
std::atomic<bool> g_headless_alerts_suppressed{ false };
std::atomic<bool> g_singletons_torn_down{ false };
uint64_t g_next_seq = 1; // Guarded by g_ring_mutex for strictly monotonic ordered publication.
uint64_t g_next_event_seq = 1; // Guarded by g_fd_mutex for strictly monotonic ordered publication.

// Aggregate run-lifetime severity counters (independent of ring eviction or pipe drops).
std::atomic<uint64_t> g_total_errors{ 0 };
std::atomic<bool> g_fail_on_error{ false };
std::atomic<uint64_t> g_total_warnings{ 0 };
std::atomic<uint64_t> g_total_shader_errors{ 0 };
std::atomic<uint64_t> g_active_shader_errors{ 0 };
std::atomic<uint64_t> g_rejected_shaders{ 0 };
std::atomic<uint64_t> g_total_script_errors{ 0 };
std::atomic<uint64_t> g_total_printerrs{ 0 };
std::atomic<uint64_t> g_total_dropped_errors{ 0 };
std::atomic<uint64_t> g_total_dropped_telemetry{ 0 };

// Leaf mutex guarding the in-process ring buffer and sequence counter.
Mutex g_ring_mutex;
std::deque<RingEntry> g_ring;

thread_local bool g_in_emit = false;

#if FLINTWAKE_ERROR_PIPE_POSIX
constexpr size_t MAX_QUEUE_RECORDS = 512;
constexpr size_t MAX_TELEMETRY_QUEUE_RECORDS = 1024;
constexpr int SHUTDOWN_DRAIN_TIMEOUT_MS = 500;
constexpr int POLL_SLICE_MS = 50;

std::mutex g_fd_mutex;
std::condition_variable g_fd_cv;
std::deque<std::string> g_fd_queue;
std::deque<std::string> g_fd_telemetry_queue;
uint64_t g_fd_dropped = 0;
uint64_t g_fd_telemetry_dropped = 0;
bool g_fd_stopping = false;
enum class WatchdogState {
	IDLE,
	REQUESTED,
	FINISHED,
};
std::atomic<WatchdogState> g_watchdog{ WatchdogState::IDLE };
bool g_summary_pending = false;
int g_summary_exit_code = 0;
bool g_summary_clean = false;
uint64_t g_summary_frame = 0;
int g_fd = -1;
std::atomic<bool> g_fd_is_socket{ false };
std::thread g_writer;
std::once_flag g_atexit_once;
#endif

// Validate UTF-8 per RFC 3629, escape JSON control chars, replace malformed bytes with \ufffd,
// and bound strictly by input bytes consumed so invalid continuation runs cannot bypass the cap.
void append_json_escaped(std::string &r_out, const char *p_str, size_t p_max_input_bytes = MAX_TEXT_FIELD_BYTES) {
	r_out.push_back('"');
	if (p_str) {
		const unsigned char *p = reinterpret_cast<const unsigned char *>(p_str);
		size_t consumed = 0;
		while (*p) {
			if (consumed >= p_max_input_bytes) {
				r_out.append("...");
				break;
			}
			unsigned char c = *p;
			if (c < 0x80) {
				p++;
				consumed++;
				switch (c) {
					case '"':
						r_out.append("\\\"");
						break;
					case '\\':
						r_out.append("\\\\");
						break;
					case '\b':
						r_out.append("\\b");
						break;
					case '\f':
						r_out.append("\\f");
						break;
					case '\n':
						r_out.append("\\n");
						break;
					case '\r':
						r_out.append("\\r");
						break;
					case '\t':
						r_out.append("\\t");
						break;
					default:
						if (c < 0x20) {
							char buf[8];
							std::snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned int>(c));
							r_out.append(buf);
						} else {
							r_out.push_back(static_cast<char>(c));
						}
						break;
				}
				continue;
			}

			// Multi-byte UTF-8 validation (RFC 3629: no overlongs, no U+D800..U+DFFF, <= U+10FFFF).
			size_t seq_len = 0;
			uint32_t cp = 0;
			bool valid = false;
			if (c >= 0xC2 && c <= 0xDF) {
				unsigned char c1 = p[1];
				if ((c1 & 0xC0) == 0x80) {
					seq_len = 2;
					valid = true;
				}
			} else if (c >= 0xE0 && c <= 0xEF) {
				unsigned char c1 = p[1];
				unsigned char c2 = c1 ? p[2] : 0;
				if ((c1 & 0xC0) == 0x80 && (c2 & 0xC0) == 0x80) {
					cp = ((c & 0x0Fu) << 12) | ((c1 & 0x3Fu) << 6) | (c2 & 0x3Fu);
					if (cp >= 0x800u && !(cp >= 0xD800u && cp <= 0xDFFFu)) {
						seq_len = 3;
						valid = true;
					}
				}
			} else if (c >= 0xF0 && c <= 0xF4) {
				unsigned char c1 = p[1];
				unsigned char c2 = c1 ? p[2] : 0;
				unsigned char c3 = c2 ? p[3] : 0;
				if ((c1 & 0xC0) == 0x80 && (c2 & 0xC0) == 0x80 && (c3 & 0xC0) == 0x80) {
					cp = ((c & 0x07u) << 18) | ((c1 & 0x3Fu) << 12) | ((c2 & 0x3Fu) << 6) | (c3 & 0x3Fu);
					if (cp >= 0x10000u && cp <= 0x10FFFFu) {
						seq_len = 4;
						valid = true;
					}
				}
			}

			if (valid) {
				r_out.append(reinterpret_cast<const char *>(p), seq_len);
				p += seq_len;
				consumed += seq_len;
			} else {
				r_out.append("\\ufffd");
				p++;
				consumed++;
			}
		}
	}
	r_out.push_back('"');
}

const char *error_type_name(ErrorHandlerType p_type) {
	switch (p_type) {
		case ERR_HANDLER_ERROR:
			return "error";
		case ERR_HANDLER_WARNING:
			return "warning";
		case ERR_HANDLER_SCRIPT:
			return "script";
		case ERR_HANDLER_SHADER:
			return "shader";
	}
	return "error";
}

const char *error_level_name(ErrorHandlerType p_type) {
	return p_type == ERR_HANDLER_WARNING ? "warning" : "error";
}

#if FLINTWAKE_ERROR_PIPE_POSIX
bool write_all_fd(int p_fd, const std::string &p_data, bool p_has_deadline, std::chrono::steady_clock::time_point p_deadline) {
	const char *ptr = p_data.data();
	size_t left = p_data.size();
	while (left > 0) {
		// A socket can't be opened again for a flag of its own, so ask for "don't wait" on each write instead.
		ssize_t written = g_fd_is_socket.load(std::memory_order_relaxed) ? ::send(p_fd, ptr, left, MSG_DONTWAIT) : ::write(p_fd, ptr, left);
		if (written > 0) {
			ptr += written;
			left -= static_cast<size_t>(written);
			continue;
		}
		if (written < 0 && errno == EINTR) {
			continue;
		}
		if (written < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
			bool stopping_now = false;
			{
				std::lock_guard<std::mutex> lock(g_fd_mutex);
				stopping_now = g_fd_stopping;
			}
			if (stopping_now && !p_has_deadline) {
				p_has_deadline = true;
				p_deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(SHUTDOWN_DRAIN_TIMEOUT_MS);
			}
			int wait_ms = POLL_SLICE_MS;
			if (p_has_deadline) {
				auto now = std::chrono::steady_clock::now();
				if (now >= p_deadline) {
					return false;
				}
				auto rem_ms = std::chrono::duration_cast<std::chrono::milliseconds>(p_deadline - now).count();
				wait_ms = static_cast<int>(rem_ms < POLL_SLICE_MS ? (rem_ms > 0 ? rem_ms : 1) : POLL_SLICE_MS);
			}
			struct pollfd pfd = {};
			pfd.fd = p_fd;
			pfd.events = POLLOUT;
			int pr = ::poll(&pfd, 1, wait_ms);
			if (pr < 0) {
				if (errno == EINTR) {
					continue;
				}
				return false;
			}
			if (pr > 0 && (pfd.revents & (POLLERR | POLLHUP | POLLNVAL))) {
				return false;
			}
			continue;
		}
		return false;
	}
	return true;
}

std::string make_summary_line(uint64_t p_seq, uint64_t p_time_usec, uint64_t p_frame, int p_exit_code, bool p_clean, bool p_watchdog) {
	const ErrorPipe::Counts c = ErrorPipe::get_counts();
	const char *lvl = (!p_watchdog && p_exit_code == 0 && c.errors == 0 && c.shader_errors == 0 && c.dropped_errors == 0) ? "info" : "warning";
	char buf[640];
	const int len = std::snprintf(buf, sizeof(buf),
			"{\"eseq\":%llu,\"type\":\"run_summary\",\"level\":\"%s\",\"ts_usec\":%llu,\"frame\":%llu,"
			"\"exit_code\":%d,\"clean_shutdown\":%s,\"errors\":%llu,\"warnings\":%llu,\"shader_errors\":%llu,"
			"\"script_errors\":%llu,\"printerrs\":%llu,\"dropped_errors\":%llu,\"dropped_telemetry\":%llu%s}\n",
			static_cast<unsigned long long>(p_seq),
			lvl,
			static_cast<unsigned long long>(p_time_usec),
			static_cast<unsigned long long>(p_frame),
			p_exit_code,
			p_clean ? "true" : "false",
			static_cast<unsigned long long>(c.errors),
			static_cast<unsigned long long>(c.warnings),
			static_cast<unsigned long long>(c.shader_errors),
			static_cast<unsigned long long>(c.script_errors),
			static_cast<unsigned long long>(c.printerrs),
			static_cast<unsigned long long>(c.dropped_errors),
			static_cast<unsigned long long>(c.dropped_telemetry),
			p_watchdog ? ",\"reason\":\"csharp_watchdog\"" : "");
	return len > 0 && static_cast<size_t>(len) < sizeof(buf) ? std::string(buf, static_cast<size_t>(len)) : std::string();
}

void writer_thread_main(int p_fd) {
	sigset_t pipe_set;
	sigemptyset(&pipe_set);
	sigaddset(&pipe_set, SIGPIPE);
	pthread_sigmask(SIG_BLOCK, &pipe_set, nullptr);

	bool has_shutdown_deadline = false;
	std::chrono::steady_clock::time_point shutdown_deadline;

	for (;;) {
		std::string line;
		bool line_is_telemetry = false;
		uint64_t dropped_batch = 0;
		uint64_t telemetry_dropped_batch = 0;
		bool stopping_now = false;
		{
			std::unique_lock<std::mutex> lock(g_fd_mutex);
			g_fd_cv.wait(lock, []() {
				return g_fd_stopping || !g_fd_queue.empty() || !g_fd_telemetry_queue.empty() || g_fd_dropped > 0 || g_fd_telemetry_dropped > 0;
			});
			stopping_now = g_fd_stopping;
			if (!g_fd_queue.empty()) {
				line = std::move(g_fd_queue.front());
				g_fd_queue.pop_front();
				line_is_telemetry = false;
			} else if (g_fd_dropped > 0) {
				dropped_batch = g_fd_dropped;
				g_fd_dropped = 0;
			} else if (!g_fd_telemetry_queue.empty()) {
				line = std::move(g_fd_telemetry_queue.front());
				g_fd_telemetry_queue.pop_front();
				line_is_telemetry = true;
			} else if (g_fd_telemetry_dropped > 0) {
				telemetry_dropped_batch = g_fd_telemetry_dropped;
				g_fd_telemetry_dropped = 0;
			} else if (g_fd_stopping) {
				if (g_watchdog.load(std::memory_order_relaxed) == WatchdogState::REQUESTED) {
					// No other thread can join us safely in this case. Keep sole ownership
					// of the stream, including the terminal line, until the caller exits.
					const int code = g_summary_exit_code;
					const uint64_t frame = g_summary_frame;
					const uint64_t seq = g_next_event_seq++;
					lock.unlock();
					const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(100);
					write_all_fd(p_fd, make_summary_line(seq, 0, frame, code, false, true), true, deadline);
					g_watchdog.store(WatchdogState::FINISHED, std::memory_order_release);
				}
				break;
			}
		}

		if (stopping_now && !has_shutdown_deadline) {
			has_shutdown_deadline = true;
			shutdown_deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(SHUTDOWN_DRAIN_TIMEOUT_MS);
		}
		if (has_shutdown_deadline && std::chrono::steady_clock::now() >= shutdown_deadline) {
			if (!line.empty()) {
				if (line_is_telemetry) {
					g_total_dropped_telemetry.fetch_add(1, std::memory_order_relaxed);
				} else {
					g_total_dropped_errors.fetch_add(1, std::memory_order_relaxed);
				}
			}
			g_fd_enabled.store(false, std::memory_order_release);
			break;
		}

		if (!line.empty()) {
			if (!write_all_fd(p_fd, line, has_shutdown_deadline, shutdown_deadline)) {
				if (line_is_telemetry) {
					g_total_dropped_telemetry.fetch_add(1, std::memory_order_relaxed);
				} else {
					g_total_dropped_errors.fetch_add(1, std::memory_order_relaxed);
				}
				g_fd_enabled.store(false, std::memory_order_release);
				break;
			}
		} else if (dropped_batch > 0) {
			std::string drop_rec = "{\"type\":\"dropped\",\"level\":\"warning\",\"count\":" + std::to_string(dropped_batch) + "}\n";
			if (!write_all_fd(p_fd, drop_rec, has_shutdown_deadline, shutdown_deadline)) {
				g_fd_enabled.store(false, std::memory_order_release);
				break;
			}
		} else if (telemetry_dropped_batch > 0) {
			std::string drop_rec = "{\"type\":\"dropped_telemetry\",\"level\":\"warning\",\"count\":" + std::to_string(telemetry_dropped_batch) + "}\n";
			if (!write_all_fd(p_fd, drop_rec, has_shutdown_deadline, shutdown_deadline)) {
				g_fd_enabled.store(false, std::memory_order_release);
				break;
			}
		}
	}
}
#endif

void publish_record(std::string &&p_body_without_opening_brace) {
	std::string full_line;
	{
		MutexLock lock(g_ring_mutex);
		uint64_t seq = g_next_seq++;
		full_line.reserve(p_body_without_opening_brace.size() + 32);
		full_line.append("{\"seq\":");
		full_line.append(std::to_string(seq));
		full_line.push_back(',');
		full_line.append(p_body_without_opening_brace);

		if (g_ring_enabled.load(std::memory_order_acquire)) {
			std::string ring_copy = full_line;
			if (!ring_copy.empty() && ring_copy.back() == '\n') {
				ring_copy.pop_back();
			}
			if (g_ring.size() >= MAX_RING_RECORDS) {
				g_ring.pop_front();
			}
			g_ring.push_back(RingEntry{ seq, std::move(ring_copy) });
		}
	}

#if FLINTWAKE_ERROR_PIPE_POSIX
	if (g_fd_enabled.load(std::memory_order_acquire)) {
		std::lock_guard<std::mutex> lock(g_fd_mutex);
		if (!g_fd_enabled.load(std::memory_order_relaxed) || g_fd_stopping) {
			return;
		}
		if (g_fd_queue.size() >= MAX_QUEUE_RECORDS) {
			g_fd_dropped++;
			g_total_dropped_errors.fetch_add(1, std::memory_order_relaxed);
			return;
		}
		g_fd_queue.push_back(std::move(full_line));
		g_fd_cv.notify_one();
	}
#endif
}

} // namespace

Error ErrorPipe::initialize(int p_fd) {
#if !FLINTWAKE_ERROR_PIPE_POSIX
	(void)p_fd;
	return ERR_UNAVAILABLE;
#else
	if (p_fd <= 2) {
		return ERR_INVALID_PARAMETER;
	}

	{
		std::lock_guard<std::mutex> lock(g_fd_mutex);
		if (p_fd == g_fd && g_writer.joinable()) {
			return OK;
		}
	}

	int fd_flags = ::fcntl(p_fd, F_GETFD);
	if (fd_flags == -1) {
		return ERR_INVALID_PARAMETER;
	}
	int fl_flags = ::fcntl(p_fd, F_GETFL);
	if (fl_flags == -1) {
		return ERR_INVALID_PARAMETER;
	}
	int accmode = fl_flags & O_ACCMODE;
	if (accmode != O_WRONLY && accmode != O_RDWR) {
		return ERR_INVALID_PARAMETER;
	}

	::fcntl(p_fd, F_SETFD, fd_flags | FD_CLOEXEC);

	// O_NONBLOCK applies to every copy of a descriptor. If the caller passed a copy of its stdout or stderr, setting it
	// here would make those lose output whenever the reader falls behind. Regular files don't need it.
	struct stat fd_stat = {};
	const bool have_stat = ::fstat(p_fd, &fd_stat) == 0;
	const bool is_socket = have_stat && S_ISSOCK(fd_stat.st_mode);
	bool has_own_file = false;
#ifdef __linux__
	if (have_stat && (S_ISFIFO(fd_stat.st_mode) || S_ISCHR(fd_stat.st_mode))) {
		// Open the same pipe or terminal again, so that only this descriptor gets the flag.
		const std::string path = "/proc/self/fd/" + std::to_string(p_fd);
		const int own_fd = ::open(path.c_str(), O_WRONLY | O_NONBLOCK | O_NOCTTY | O_CLOEXEC);
		if (own_fd >= 0) {
			has_own_file = ::dup3(own_fd, p_fd, O_CLOEXEC) == p_fd;
			::close(own_fd);
		}
	}
#endif
	if (!has_own_file && !is_socket && !(have_stat && S_ISREG(fd_stat.st_mode))) {
		::fcntl(p_fd, F_SETFL, fl_flags | O_NONBLOCK);
	}
#ifdef __APPLE__
	::fcntl(p_fd, F_SETNOSIGPIPE, 1);
#endif

	shutdown();

	{
		std::lock_guard<std::mutex> lock(g_fd_mutex);
		g_fd = p_fd;
		g_fd_is_socket.store(is_socket, std::memory_order_relaxed);
		g_fd_stopping = false;
		g_watchdog.store(WatchdogState::IDLE, std::memory_order_release);
		g_summary_pending = false;
		g_fd_dropped = 0;
		g_fd_telemetry_dropped = 0;
		g_fd_queue.clear();
		g_fd_telemetry_queue.clear();
		g_fd_enabled.store(true, std::memory_order_release);
	}

	std::call_once(g_atexit_once, []() {
		std::atexit(ErrorPipe::shutdown);
	});

	g_writer = std::thread(writer_thread_main, p_fd);
	return OK;
#endif
}

void ErrorPipe::shutdown() {
#if FLINTWAKE_ERROR_PIPE_POSIX
	int fd_to_close = -1;
	{
		std::lock_guard<std::mutex> lock(g_fd_mutex);
		if (!g_writer.joinable() && g_fd < 0) {
			g_fd_enabled.store(false, std::memory_order_release);
			return;
		}
		g_fd_enabled.store(false, std::memory_order_release);
		g_fd_stopping = true;
		fd_to_close = g_fd;
		g_fd = -1;
	}
	g_fd_cv.notify_all();
	if (g_writer.joinable()) {
		g_writer.join();
	}
	bool write_summary = false;
	int summary_exit_code = 0;
	bool summary_clean = false;
	uint64_t summary_frame = 0;
	uint64_t summary_eseq = 0;
	{
		std::lock_guard<std::mutex> lock(g_fd_mutex);
		if (!g_fd_queue.empty()) {
			g_total_dropped_errors.fetch_add(g_fd_queue.size(), std::memory_order_relaxed);
		}
		if (!g_fd_telemetry_queue.empty()) {
			g_total_dropped_telemetry.fetch_add(g_fd_telemetry_queue.size(), std::memory_order_relaxed);
		}
		g_fd_queue.clear();
		g_fd_telemetry_queue.clear();
		g_fd_dropped = 0;
		g_fd_telemetry_dropped = 0;
		g_fd_stopping = false;
		if (g_summary_pending && fd_to_close > 2) {
			write_summary = true;
			summary_exit_code = g_summary_exit_code;
			summary_clean = g_summary_clean;
			summary_frame = g_summary_frame;
			summary_eseq = g_next_event_seq++;
			g_summary_pending = false;
		}
	}
	if (write_summary) {
		// Write the terminal run_summary synchronously after joining g_writer so it can
		// never be evicted by a full telemetry queue and always reflects final drop counts.
		const uint64_t ts_usec = OS::get_singleton() ? OS::get_singleton()->get_ticks_usec() : 0;
		const std::string summary_line = make_summary_line(summary_eseq, ts_usec, summary_frame, summary_exit_code, summary_clean, false);
		if (!summary_line.empty()) {
			const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(200);

			// If the reader is gone, this write raises SIGPIPE, which would end the process and change its exit code.
			sigset_t pipe_set, old_set, pending;
			sigemptyset(&pipe_set);
			sigaddset(&pipe_set, SIGPIPE);
			pthread_sigmask(SIG_BLOCK, &pipe_set, &old_set);
			sigpending(&pending);
			const bool was_pending = sigismember(&pending, SIGPIPE) == 1;
			write_all_fd(fd_to_close, summary_line, true, deadline);
			sigpending(&pending);
			if (!was_pending && sigismember(&pending, SIGPIPE) == 1) {
				int sig = 0;
				sigwait(&pipe_set, &sig);
			}
			pthread_sigmask(SIG_SETMASK, &old_set, nullptr);
		}
	}
	if (fd_to_close > 2) {
		::close(fd_to_close);
	}
#endif
}

bool ErrorPipe::is_enabled() {
	return g_fd_enabled.load(std::memory_order_acquire);
}

void ErrorPipe::set_ring_enabled(bool p_enabled) {
	g_ring_enabled.store(p_enabled, std::memory_order_release);
	if (!p_enabled) {
		MutexLock lock(g_ring_mutex);
		g_ring.clear();
	}
}

bool ErrorPipe::is_ring_enabled() {
	return g_ring_enabled.load(std::memory_order_acquire);
}

void ErrorPipe::tail_ring(uint64_t p_since_seq, uint32_t p_max, Vector<String> &r_lines, uint64_t &r_next_seq, uint64_t &r_dropped_gap, bool p_clear) {
	r_lines.clear();
	r_dropped_gap = 0;
	std::deque<std::string> copied;
	{
		MutexLock lock(g_ring_mutex);
		uint64_t current_next = g_next_seq;
		if (!g_ring.empty() && p_since_seq > 0 && p_since_seq < g_ring.front().seq) {
			r_dropped_gap = g_ring.front().seq - p_since_seq;
		}
		const uint32_t cap = p_max == 0 ? MAX_RING_RECORDS : p_max;
		uint64_t last_returned_seq = 0;
		bool truncated = false;
		for (const RingEntry &e : g_ring) {
			if (e.seq >= p_since_seq) {
				if (copied.size() >= cap) {
					truncated = true;
					break;
				}
				copied.push_back(e.line);
				last_returned_seq = e.seq;
			}
		}
		r_next_seq = truncated ? (last_returned_seq + 1) : current_next;
		if (p_clear && last_returned_seq > 0) {
			while (!g_ring.empty() && g_ring.front().seq <= last_returned_seq) {
				g_ring.pop_front();
			}
		}
	}
	// Convert to Godot String AFTER unlocking leaf mutex so any allocation/error cannot deadlock.
	r_lines.resize(static_cast<int>(copied.size()));
	for (size_t i = 0; i < copied.size(); i++) {
		r_lines.write[static_cast<int>(i)] = String::utf8(copied[i].data(), static_cast<int>(copied[i].size()));
	}
}

void ErrorPipe::set_fail_on_error(bool p_enabled) {
	g_fail_on_error.store(p_enabled, std::memory_order_relaxed);
}

uint64_t ErrorPipe::errors_requiring_failure() {
	return g_fail_on_error.load(std::memory_order_relaxed) ? g_total_errors.load(std::memory_order_relaxed) : 0;
}

ErrorPipe::Counts ErrorPipe::get_counts() {
	Counts c;
	c.errors = g_total_errors.load(std::memory_order_relaxed);
	c.warnings = g_total_warnings.load(std::memory_order_relaxed);
	c.shader_errors = g_total_shader_errors.load(std::memory_order_relaxed);
	c.active_shader_errors = g_active_shader_errors.load(std::memory_order_relaxed) + g_rejected_shaders.load(std::memory_order_relaxed);
	c.script_errors = g_total_script_errors.load(std::memory_order_relaxed);
	c.printerrs = g_total_printerrs.load(std::memory_order_relaxed);
	c.dropped_errors = g_total_dropped_errors.load(std::memory_order_relaxed);
	c.dropped_telemetry = g_total_dropped_telemetry.load(std::memory_order_relaxed);
	return c;
}

uint64_t ErrorPipe::reset_active_shader_errors() {
	return g_active_shader_errors.exchange(0, std::memory_order_relaxed);
}

void ErrorPipe::add_active_shader_errors(uint64_t p_count) {
	g_active_shader_errors.fetch_add(p_count, std::memory_order_relaxed);
}

void ErrorPipe::resolve_shader_rejection() {
	g_rejected_shaders.fetch_sub(1, std::memory_order_relaxed);
}

void ErrorPipe::emit_error(const char *p_function, const char *p_file, int p_line,
		const char *p_error, const char *p_message, ErrorHandlerType p_type,
		const Vector<Ref<ScriptBacktrace>> &p_backtraces, bool p_live_shader) {
	if (p_type == ERR_HANDLER_WARNING) {
		g_total_warnings.fetch_add(1, std::memory_order_relaxed);
	} else {
		g_total_errors.fetch_add(1, std::memory_order_relaxed);
		if (p_type == ERR_HANDLER_SHADER) {
			g_total_shader_errors.fetch_add(1, std::memory_order_relaxed);
			(p_live_shader ? g_rejected_shaders : g_active_shader_errors).fetch_add(1, std::memory_order_relaxed);
		} else if (p_type == ERR_HANDLER_SCRIPT) {
			g_total_script_errors.fetch_add(1, std::memory_order_relaxed);
		}
	}
	if ((!g_fd_enabled.load(std::memory_order_acquire) && !g_ring_enabled.load(std::memory_order_acquire)) || g_in_emit) {
		return;
	}
	g_in_emit = true;

	uint64_t ts_usec = OS::get_singleton() ? OS::get_singleton()->get_ticks_usec() : 0;
	uint64_t frame = Engine::get_singleton() ? Engine::get_singleton()->get_process_frames() : 0;

	std::string out;
	out.reserve(512);
	out.append("\"type\":");
	append_json_escaped(out, error_type_name(p_type));
	out.append(",\"level\":");
	append_json_escaped(out, error_level_name(p_type));
	out.append(",\"ts_usec\":");
	out.append(std::to_string(ts_usec));
	out.append(",\"frame\":");
	out.append(std::to_string(frame));
	out.append(",\"function\":");
	append_json_escaped(out, p_function ? p_function : "");
	out.append(",\"file\":");
	append_json_escaped(out, p_file ? p_file : "");
	out.append(",\"line\":");
	out.append(std::to_string(p_line));
	out.append(",\"error\":");
	append_json_escaped(out, p_error ? p_error : "");
	out.append(",\"message\":");
	append_json_escaped(out, p_message ? p_message : "");

	if (!p_backtraces.is_empty()) {
		bool any_frames = false;
		int bt_emitted = 0;
		for (const Ref<ScriptBacktrace> &bt : p_backtraces) {
			if (bt.is_null() || bt->is_empty()) {
				continue;
			}
			if (bt_emitted >= MAX_BACKTRACES) {
				break;
			}
			if (!any_frames) {
				out.append(",\"backtraces\":[");
				any_frames = true;
			} else {
				out.push_back(',');
			}
			out.append("{\"lang\":");
			CharString lang_utf8 = bt->get_language_name().utf8();
			append_json_escaped(out, lang_utf8.get_data());
			out.append(",\"frames\":[");
			int frame_count = bt->get_frame_count();
			if (frame_count > MAX_FRAMES_PER_BACKTRACE) {
				frame_count = MAX_FRAMES_PER_BACKTRACE;
			}
			for (int i = 0; i < frame_count; i++) {
				if (i > 0) {
					out.push_back(',');
				}
				CharString fn_utf8 = bt->get_frame_function(i).utf8();
				CharString file_utf8 = bt->get_frame_file(i).utf8();
				out.append("{\"function\":");
				append_json_escaped(out, fn_utf8.get_data());
				out.append(",\"file\":");
				append_json_escaped(out, file_utf8.get_data());
				out.append(",\"line\":");
				out.append(std::to_string(bt->get_frame_line(i)));
				out.push_back('}');
			}
			out.append("]}");
			bt_emitted++;
		}
		if (any_frames) {
			out.push_back(']');
		}
	}

	out.append("}\n");
	publish_record(std::move(out));
	g_in_emit = false;
}

void ErrorPipe::emit_printerr(const String &p_string) {
	g_total_printerrs.fetch_add(1, std::memory_order_relaxed);
	if ((!g_fd_enabled.load(std::memory_order_acquire) && !g_ring_enabled.load(std::memory_order_acquire)) || g_in_emit) {
		return;
	}
	g_in_emit = true;

	uint64_t ts_usec = OS::get_singleton() ? OS::get_singleton()->get_ticks_usec() : 0;
	uint64_t frame = Engine::get_singleton() ? Engine::get_singleton()->get_process_frames() : 0;
	CharString utf8 = p_string.utf8();

	std::string out;
	out.reserve(256);
	out.append("\"type\":\"printerr\",\"level\":\"error\",\"ts_usec\":");
	out.append(std::to_string(ts_usec));
	out.append(",\"frame\":");
	out.append(std::to_string(frame));
	out.append(",\"message\":");
	append_json_escaped(out, utf8.get_data());
	out.append("}\n");
	publish_record(std::move(out));
	g_in_emit = false;
}

String ErrorPipe::json_escape(const String &p_str, size_t p_max_input_bytes) {
	CharString utf8 = p_str.utf8();
	std::string escaped;
	escaped.reserve(static_cast<size_t>(utf8.length()) + 16);
	append_json_escaped(escaped, utf8.get_data(), p_max_input_bytes);
	return String::utf8(escaped.data(), static_cast<int>(escaped.size()));
}

void ErrorPipe::emit_event(const char *p_type, const char *p_level, const char *p_fields_json) {
#if !FLINTWAKE_ERROR_PIPE_POSIX
	(void)p_type;
	(void)p_level;
	(void)p_fields_json;
	return;
#else
	if (!g_fd_enabled.load(std::memory_order_acquire) || g_in_emit) {
		return;
	}
	g_in_emit = true;

	const bool singletons_alive = !g_singletons_torn_down.load(std::memory_order_acquire);
	const uint64_t ts_usec = (singletons_alive && OS::get_singleton()) ? OS::get_singleton()->get_ticks_usec() : 0;
	const uint64_t frame = (singletons_alive && Engine::get_singleton()) ? Engine::get_singleton()->get_process_frames() : 0;

	std::string body;
	body.reserve(224 + (p_fields_json ? std::strlen(p_fields_json) : 0));
	body.append(",\"type\":");
	append_json_escaped(body, p_type ? p_type : "event");
	body.append(",\"level\":");
	append_json_escaped(body, p_level ? p_level : "info");
	body.append(",\"ts_usec\":");
	body.append(std::to_string(ts_usec));
	body.append(",\"frame\":");
	body.append(std::to_string(frame));
	if (p_fields_json && p_fields_json[0] != '\0') {
		body.push_back(',');
		body.append(p_fields_json);
	}
	body.append("}\n");

	{
		std::lock_guard<std::mutex> lock(g_fd_mutex);
		if (g_fd_enabled.load(std::memory_order_relaxed) && !g_fd_stopping) {
			if (g_fd_telemetry_queue.size() >= MAX_TELEMETRY_QUEUE_RECORDS) {
				g_fd_telemetry_dropped++;
				g_total_dropped_telemetry.fetch_add(1, std::memory_order_relaxed);
			} else {
				// Allocate eseq under g_fd_mutex so telemetry sequence numbers are strictly monotonic on wire.
				const uint64_t eseq = g_next_event_seq++;
				std::string out;
				out.reserve(body.size() + 32);
				out.append("{\"eseq\":");
				out.append(std::to_string(eseq));
				out.append(body);
				g_fd_telemetry_queue.push_back(std::move(out));
				g_fd_cv.notify_one();
			}
		}
	}

	g_in_emit = false;
#endif
}

void ErrorPipe::request_watchdog_summary(int p_exit_code, uint64_t p_frame) {
#if FLINTWAKE_ERROR_PIPE_POSIX
	// A stopped script may own any lock. All watchdog threads give the writer
	// the same bounded opportunity to finish, even if the reader has stalled.
	const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(SHUTDOWN_DRAIN_TIMEOUT_MS + 200);
	while (std::chrono::steady_clock::now() < deadline) {
		if (!g_fd_enabled.load(std::memory_order_acquire)) {
			if (g_watchdog.load(std::memory_order_acquire) != WatchdogState::REQUESTED) {
				return;
			}
		} else {
			std::unique_lock<std::mutex> lock(g_fd_mutex, std::try_to_lock);
			if (lock.owns_lock() && !g_fd_stopping && g_fd_enabled.load(std::memory_order_relaxed)) {
				g_summary_exit_code = p_exit_code;
				g_summary_frame = p_frame;
				g_summary_pending = false;
				g_fd_stopping = true;
				g_watchdog.store(WatchdogState::REQUESTED, std::memory_order_release);
				g_fd_enabled.store(false, std::memory_order_release);
				lock.unlock();
				g_fd_cv.notify_one();
			}
		}
		std::this_thread::sleep_for(std::chrono::milliseconds(5));
	}
#else
	(void)p_exit_code;
	(void)p_frame;
#endif
}

void ErrorPipe::emit_run_summary(int p_exit_code, bool p_clean_shutdown, uint64_t p_frame_override) {
#if !FLINTWAKE_ERROR_PIPE_POSIX
	(void)p_exit_code;
	(void)p_clean_shutdown;
	(void)p_frame_override;
	return;
#else
	std::lock_guard<std::mutex> lock(g_fd_mutex);
	if (g_fd_stopping || (g_fd <= 2 && !g_fd_enabled.load(std::memory_order_acquire))) {
		return;
	}
	g_summary_pending = true;
	g_summary_exit_code = p_exit_code;
	g_summary_clean = p_clean_shutdown;
	if (p_frame_override != UINT64_MAX) {
		g_summary_frame = p_frame_override;
	} else {
		const bool singletons_alive = !g_singletons_torn_down.load(std::memory_order_acquire);
		g_summary_frame = (singletons_alive && Engine::get_singleton()) ? Engine::get_singleton()->get_process_frames() : 0;
	}
#endif
}

void ErrorPipe::set_headless_alerts_suppressed(bool p_suppressed) {
	g_headless_alerts_suppressed.store(p_suppressed, std::memory_order_release);
}

bool ErrorPipe::is_headless_alerts_suppressed() {
	return g_headless_alerts_suppressed.load(std::memory_order_acquire);
}

void ErrorPipe::begin_teardown_singletons() {
	g_singletons_torn_down.store(true, std::memory_order_release);
}
