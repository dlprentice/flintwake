/**************************************************************************/
/*  mcp_socket_server.cpp                                                 */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#include "mcp_socket_server.h"

#include "agent_bridge.h"
#include "agent_commands.h"

#include "core/io/json.h"
#include "core/string/ustring.h"
#include "core/variant/array.h"
#include "core/variant/dictionary.h"
#include "core/version.h"

#include <chrono>
#include <cmath>
#include <cstring>

#if defined(UNIX_ENABLED) && defined(THREADS_ENABLED) && !defined(WEB_ENABLED)
#define FLINTWAKE_MCP_UNIX 1
#include <cerrno>
#include <fcntl.h>
#include <poll.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>
#else
#define FLINTWAKE_MCP_UNIX 0
#endif

namespace {

constexpr size_t MAX_LINE_BYTES = 4 * 1024 * 1024;
constexpr size_t MAX_CLIENTS = 4;
constexpr size_t OUT_HIGH_WATER_BYTES = 8 * 1024 * 1024;
constexpr size_t OUT_HARD_CAP_BYTES = 16 * 1024 * 1024;
constexpr int WRITE_DEADLINE_MS = 2000;
constexpr int SHUTDOWN_FLUSH_MS = 250;

const char *SUPPORTED_MCP_VERSIONS[] = {
	"2025-11-25",
	"2025-06-18",
	"2024-11-05",
};

// Strict RFC 3629 UTF-8 validation without calling String::utf8() so malformed input cannot spam ErrorPipe.
bool is_valid_utf8(const char *p_data, size_t p_len) {
	const unsigned char *p = reinterpret_cast<const unsigned char *>(p_data);
	size_t i = 0;
	while (i < p_len) {
		unsigned char c = p[i];
		if (c < 0x80) {
			i++;
			continue;
		}
		if (c >= 0xC2 && c <= 0xDF) {
			if (i + 1 >= p_len || (p[i + 1] & 0xC0) != 0x80) {
				return false;
			}
			i += 2;
		} else if (c >= 0xE0 && c <= 0xEF) {
			if (i + 2 >= p_len || (p[i + 1] & 0xC0) != 0x80 || (p[i + 2] & 0xC0) != 0x80) {
				return false;
			}
			uint32_t cp = ((c & 0x0Fu) << 12) | ((p[i + 1] & 0x3Fu) << 6) | (p[i + 2] & 0x3Fu);
			if (cp < 0x800u || (cp >= 0xD800u && cp <= 0xDFFFu)) {
				return false;
			}
			i += 3;
		} else if (c >= 0xF0 && c <= 0xF4) {
			if (i + 3 >= p_len || (p[i + 1] & 0xC0) != 0x80 || (p[i + 2] & 0xC0) != 0x80 || (p[i + 3] & 0xC0) != 0x80) {
				return false;
			}
			uint32_t cp = ((c & 0x07u) << 18) | ((p[i + 1] & 0x3Fu) << 12) | ((p[i + 2] & 0x3Fu) << 6) | (p[i + 3] & 0x3Fu);
			if (cp < 0x10000u || cp > 0x10FFFFu) {
				return false;
			}
			i += 4;
		} else {
			return false;
		}
	}
	return true;
}

std::string json_escape_str(const String &p_str) {
	String quoted = JSON::stringify(Variant(p_str), "", false);
	CharString utf8 = quoted.utf8();
	return std::string(utf8.get_data(), static_cast<size_t>(utf8.length()));
}

std::string build_rpc_error_raw(const std::string &p_id_json, int p_code, const String &p_msg) {
	std::string out = "{\"jsonrpc\":\"2.0\",\"id\":";
	out += p_id_json;
	out += ",\"error\":{\"code\":";
	out += std::to_string(p_code);
	out += ",\"message\":";
	out += json_escape_str(p_msg);
	out += "}}\n";
	return out;
}

std::string build_rpc_result_raw(const std::string &p_id_json, const std::string &p_result_json) {
	std::string out = "{\"jsonrpc\":\"2.0\",\"id\":";
	out += p_id_json;
	out += ",\"result\":";
	out += p_result_json;
	out += "}\n";
	return out;
}

// Preserve integer JSON-RPC ids (reject >= 2^53 where double loses integer precision).
bool serialize_rpc_id(const Dictionary &p_msg, bool &r_has_id, std::string &r_id_json) {
	if (!p_msg.has("id")) {
		r_has_id = false;
		return true;
	}
	r_has_id = true;
	Variant id_v = p_msg["id"];
	switch (id_v.get_type()) {
		case Variant::INT: {
			int64_t v = int64_t(id_v);
			if (v > 9007199254740991LL || v < -9007199254740991LL) {
				return false;
			}
			r_id_json = std::to_string(v);
			return true;
		}
		case Variant::FLOAT: {
			double d = double(id_v);
			if (!std::isfinite(d) || std::floor(d) != d || d < -9007199254740991.0 || d > 9007199254740991.0) {
				return false;
			}
			r_id_json = std::to_string(static_cast<int64_t>(d));
			return true;
		}
		case Variant::STRING: {
			r_id_json = json_escape_str(String(id_v));
			return true;
		}
		default:
			return false;
	}
}

#if FLINTWAKE_MCP_UNIX
int create_unix_socket_nonblock_cloexec() {
#if defined(SOCK_CLOEXEC) && defined(SOCK_NONBLOCK)
	return ::socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
#else
	int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
	if (fd < 0) {
		return -1;
	}
	int fd_fl = ::fcntl(fd, F_GETFD);
	if (fd_fl < 0 || ::fcntl(fd, F_SETFD, fd_fl | FD_CLOEXEC) != 0) {
		::close(fd);
		return -1;
	}
	int fl = ::fcntl(fd, F_GETFL);
	if (fl < 0 || ::fcntl(fd, F_SETFL, fl | O_NONBLOCK) != 0) {
		::close(fd);
		return -1;
	}
	return fd;
#endif
}

bool check_peer_same_uid(int p_fd) {
#if defined(__linux__)
	struct ucred cred = {};
	socklen_t len = sizeof(cred);
	if (::getsockopt(p_fd, SOL_SOCKET, SO_PEERCRED, &cred, &len) != 0) {
		return false;
	}
	return cred.uid == ::getuid();
#elif defined(__APPLE__) || defined(__FreeBSD__) || defined(__OpenBSD__) || defined(__NetBSD__)
	uid_t euid = 0;
	gid_t egid = 0;
	if (::getpeereid(p_fd, &euid, &egid) != 0) {
		return false;
	}
	return euid == ::getuid();
#else
	return false; // Fail closed on unknown platforms without peer-credential APIs.
#endif
}

bool probe_socket_live(const CharString &p_path_utf8) {
	int s = create_unix_socket_nonblock_cloexec();
	if (s < 0) {
		return true;
	}
	struct sockaddr_un addr = {};
	addr.sun_family = AF_UNIX;
	std::memcpy(addr.sun_path, p_path_utf8.get_data(), static_cast<size_t>(p_path_utf8.length()) + 1);
	int rc = ::connect(s, reinterpret_cast<const struct sockaddr *>(&addr), sizeof(addr));
	int err = errno;
	::close(s);
	if (rc == 0 || err == EINPROGRESS || err == EAGAIN) {
		return true;
	}
	return err != ECONNREFUSED && err != ENOENT;
}
#endif

} // namespace

McpSocketServer::~McpSocketServer() {
	stop();
}

void McpSocketServer::wake_io_thread() {
#if FLINTWAKE_MCP_UNIX
	if (wake_pipe[1] >= 0) {
		uint8_t b = 1;
		ssize_t ignored = ::write(wake_pipe[1], &b, 1);
		(void)ignored;
	}
#endif
}

Error McpSocketServer::start(AgentBridge *p_bridge, const String &p_socket_path) {
#if !FLINTWAKE_MCP_UNIX
	(void)p_bridge;
	(void)p_socket_path;
	return ERR_UNAVAILABLE;
#else
	if (running.load(std::memory_order_acquire)) {
		return OK;
	}
	bridge = p_bridge;
	socket_path = p_socket_path;

	CharString path_utf8 = p_socket_path.utf8();
	const size_t path_len = static_cast<size_t>(path_utf8.length());
	struct sockaddr_un addr = {};
	if (path_len == 0 || path_len >= sizeof(addr.sun_path)) {
		ERR_PRINT(vformat("AgentBridge: MCP socket path length %d exceeds POSIX sun_path limit (%d).", int64_t(path_len), int64_t(sizeof(addr.sun_path) - 1)));
		return ERR_INVALID_PARAMETER;
	}
	if (path_utf8[0] == '@' || std::memchr(path_utf8.get_data(), '\0', path_len) != nullptr) {
		ERR_PRINT("AgentBridge: abstract namespace Unix sockets are rejected.");
		return ERR_INVALID_PARAMETER;
	}

	String parent_dir = p_socket_path.get_base_dir();
	if (parent_dir.is_empty()) {
		parent_dir = ".";
	}
	{
		CharString dir_utf8 = parent_dir.utf8();
		struct stat dst = {};
		if (::lstat(dir_utf8.get_data(), &dst) != 0) {
			if (::mkdir(dir_utf8.get_data(), 0700) != 0 && errno != EEXIST) {
				ERR_PRINT(vformat("AgentBridge: failed to create socket parent dir '%s' (errno=%d).", parent_dir, errno));
				return ERR_CANT_CREATE;
			}
			if (::lstat(dir_utf8.get_data(), &dst) != 0) {
				return ERR_CANT_CREATE;
			}
		}
		if (!S_ISDIR(dst.st_mode) || S_ISLNK(dst.st_mode) || dst.st_uid != ::getuid()) {
			ERR_PRINT(vformat("AgentBridge: socket parent dir '%s' must be a non-symlink directory owned by current user.", parent_dir));
			return ERR_UNAUTHORIZED;
		}
		if ((dst.st_mode & 0077) != 0) {
			ERR_PRINT(vformat("AgentBridge: socket parent dir '%s' must not be group/world accessible (use chmod 0700).", parent_dir));
			return ERR_UNAUTHORIZED;
		}
	}

	// Acquire exclusive process-lifetime flock on <path>.lock; verify regular file owned by current UID and inode match.
	lock_path = p_socket_path + ".lock";
	CharString lock_utf8 = lock_path.utf8();
	for (int attempt = 0; attempt < 3; attempt++) {
		int fd = ::open(lock_utf8.get_data(), O_WRONLY | O_CREAT | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC, 0600);
		if (fd < 0) {
			ERR_PRINT(vformat("AgentBridge: failed to open socket lock '%s' (errno=%d).", lock_path, errno));
			return ERR_CANT_CREATE;
		}
		struct stat fst = {};
		if (::fstat(fd, &fst) != 0 || !S_ISREG(fst.st_mode) || fst.st_uid != ::getuid()) {
			::close(fd);
			ERR_PRINT(vformat("AgentBridge: socket lock '%s' is not a regular file owned by current user.", lock_path));
			return ERR_UNAUTHORIZED;
		}
		if (::flock(fd, LOCK_EX | LOCK_NB) != 0) {
			::close(fd);
			ERR_PRINT(vformat("AgentBridge: socket '%s' is already locked by another Flintwake instance.", p_socket_path));
			return ERR_ALREADY_IN_USE;
		}
		struct stat lst = {};
		if (::lstat(lock_utf8.get_data(), &lst) == 0 && lst.st_dev == fst.st_dev && lst.st_ino == fst.st_ino) {
			lock_fd = fd;
			break;
		}
		::close(fd);
	}
	if (lock_fd < 0) {
		ERR_PRINT(vformat("AgentBridge: lock file race while acquiring '%s'.", lock_path));
		return ERR_ALREADY_IN_USE;
	}

	struct stat sst = {};
	if (::lstat(path_utf8.get_data(), &sst) == 0) {
		if (!S_ISSOCK(sst.st_mode)) {
			::close(lock_fd);
			lock_fd = -1;
			ERR_PRINT(vformat("AgentBridge: refusing to overwrite non-socket file at '%s'.", p_socket_path));
			return ERR_ALREADY_EXISTS;
		}
		if (probe_socket_live(path_utf8)) {
			::close(lock_fd);
			lock_fd = -1;
			ERR_PRINT(vformat("AgentBridge: live MCP server already listening on '%s'.", p_socket_path));
			return ERR_ALREADY_IN_USE;
		}
		::unlink(path_utf8.get_data());
	}

	listen_fd = create_unix_socket_nonblock_cloexec();
	if (listen_fd < 0) {
		::close(lock_fd);
		lock_fd = -1;
		ERR_PRINT(vformat("AgentBridge: socket() failed (errno=%d).", errno));
		return ERR_CANT_CREATE;
	}

	addr.sun_family = AF_UNIX;
	std::memcpy(addr.sun_path, path_utf8.get_data(), path_len + 1);
	if (::bind(listen_fd, reinterpret_cast<const struct sockaddr *>(&addr), sizeof(addr)) != 0) {
		int e = errno;
		::close(listen_fd);
		listen_fd = -1;
		::close(lock_fd);
		lock_fd = -1;
		ERR_PRINT(vformat("AgentBridge: bind('%s') failed (errno=%d).", p_socket_path, e));
		return ERR_CANT_CREATE;
	}
	::chmod(path_utf8.get_data(), 0600);

	struct stat bound_st = {};
	if (::lstat(path_utf8.get_data(), &bound_st) == 0 && S_ISSOCK(bound_st.st_mode)) {
		bound_dev = static_cast<uint64_t>(bound_st.st_dev);
		bound_ino = static_cast<uint64_t>(bound_st.st_ino);
		bound_inode_valid = true;
	}

	if (::listen(listen_fd, 8) != 0) {
		int e = errno;
		::close(listen_fd);
		listen_fd = -1;
		::unlink(path_utf8.get_data());
		::close(lock_fd);
		lock_fd = -1;
		ERR_PRINT(vformat("AgentBridge: listen('%s') failed (errno=%d).", p_socket_path, e));
		return ERR_CANT_CREATE;
	}

#if defined(__linux__)
	if (::pipe2(wake_pipe, O_CLOEXEC | O_NONBLOCK) != 0) {
#else
	if (::pipe(wake_pipe) != 0) {
#endif
		::close(listen_fd);
		listen_fd = -1;
		::unlink(path_utf8.get_data());
		::close(lock_fd);
		lock_fd = -1;
		return ERR_CANT_CREATE;
	}
#if !defined(__linux__)
	::fcntl(wake_pipe[0], F_SETFD, FD_CLOEXEC);
	::fcntl(wake_pipe[1], F_SETFD, FD_CLOEXEC);
	::fcntl(wake_pipe[0], F_SETFL, O_NONBLOCK);
	::fcntl(wake_pipe[1], F_SETFL, O_NONBLOCK);
#endif

	String tools_str = AgentCommands::build_tools_list_json();
	CharString tools_utf8 = tools_str.utf8();
	cached_tools_list_json.assign(tools_utf8.get_data(), static_cast<size_t>(tools_utf8.length()));

	stop_requested.store(false, std::memory_order_release);
	running.store(true, std::memory_order_release);
	io_thread = std::thread(&McpSocketServer::io_thread_main, this);
	return OK;
#endif
}

void McpSocketServer::stop() {
#if FLINTWAKE_MCP_UNIX
	if (!running.load(std::memory_order_acquire) && !io_thread.joinable()) {
		return;
	}
	stop_requested.store(true, std::memory_order_release);
	wake_io_thread();
	if (io_thread.joinable()) {
		io_thread.join();
	}
	running.store(false, std::memory_order_release);

	if (listen_fd >= 0) {
		::close(listen_fd);
		listen_fd = -1;
	}
	if (wake_pipe[0] >= 0) {
		::close(wake_pipe[0]);
		wake_pipe[0] = -1;
	}
	if (wake_pipe[1] >= 0) {
		::close(wake_pipe[1]);
		wake_pipe[1] = -1;
	}

	if (bound_inode_valid && !socket_path.is_empty()) {
		CharString path_utf8 = socket_path.utf8();
		struct stat st = {};
		if (::lstat(path_utf8.get_data(), &st) == 0 && S_ISSOCK(st.st_mode) &&
				static_cast<uint64_t>(st.st_dev) == bound_dev && static_cast<uint64_t>(st.st_ino) == bound_ino) {
			::unlink(path_utf8.get_data());
		}
		bound_inode_valid = false;
	}

	// Unlink lockfile WHILE STILL HOLDING lock_fd, then close lock_fd (prevents split-inode race).
	if (lock_fd >= 0) {
		if (!lock_path.is_empty()) {
			::unlink(lock_path.utf8().get_data());
		}
		::close(lock_fd);
		lock_fd = -1;
	}

	{
		std::lock_guard<std::mutex> lock(out_mutex);
		out_queue.clear();
	}
#endif
}

void McpSocketServer::post_reply(uint64_t p_client_id, uint64_t p_client_gen, const std::string &p_id_json, std::string &&p_json_line) {
#if FLINTWAKE_MCP_UNIX
	{
		std::lock_guard<std::mutex> lock(out_mutex);
		out_queue.push_back(OutboundMsg{ p_client_id, p_client_gen, p_id_json, std::move(p_json_line) });
	}
	wake_io_thread();
#else
	(void)p_client_id;
	(void)p_client_gen;
	(void)p_id_json;
	(void)p_json_line;
#endif
}

void McpSocketServer::handle_json_line(uint64_t p_client_id, uint64_t p_client_gen, bool &r_initialized, int &r_waiting, const std::string &p_line, std::string &r_immediate_reply) {
	r_immediate_reply.clear();
	if (p_line.empty()) {
		return;
	}
	if (!is_valid_utf8(p_line.data(), p_line.size())) {
		r_immediate_reply = build_rpc_error_raw("null", -32700, "Parse error: invalid UTF-8");
		return;
	}

	String line_str = String::utf8(p_line.data(), static_cast<int>(p_line.size()));
	Ref<JSON> parser;
	parser.instantiate();
	if (parser->parse(line_str) != OK) {
		r_immediate_reply = build_rpc_error_raw("null", -32700, "Parse error: invalid JSON");
		return;
	}
	Variant root = parser->get_data();
	if (root.get_type() != Variant::DICTIONARY) {
		r_immediate_reply = build_rpc_error_raw("null", -32600, "Invalid Request: expected JSON-RPC object");
		return;
	}
	Dictionary msg = root;

	if (!msg.has("jsonrpc") || msg["jsonrpc"].get_type() != Variant::STRING || String(msg["jsonrpc"]) != "2.0") {
		bool hi = false;
		std::string idj = "null";
		serialize_rpc_id(msg, hi, idj);
		r_immediate_reply = build_rpc_error_raw(hi ? idj : "null", -32600, "Invalid Request: jsonrpc must be \"2.0\"");
		return;
	}

	bool has_id = false;
	std::string id_json = "null";
	if (!serialize_rpc_id(msg, has_id, id_json)) {
		r_immediate_reply = build_rpc_error_raw("null", -32600, "Invalid Request: id must be safe integer (|id| < 2^53) or string");
		return;
	}

	// Client responses (no method, has result or error) must never receive a reply.
	if (!msg.has("method") && (msg.has("result") || msg.has("error"))) {
		return;
	}

	if (!msg.has("method") || msg["method"].get_type() != Variant::STRING) {
		if (has_id) {
			r_immediate_reply = build_rpc_error_raw(id_json, -32600, "Invalid Request: missing string method");
		}
		return;
	}
	String method = msg["method"];
	Dictionary params;
	if (msg.has("params")) {
		if (msg["params"].get_type() != Variant::DICTIONARY) {
			if (has_id) {
				r_immediate_reply = build_rpc_error_raw(id_json, -32602, "Invalid params: expected JSON object");
			}
			return;
		}
		params = msg["params"];
	}

	// JSON-RPC notifications (no id) NEVER receive a reply.
	if (!has_id) {
		return;
	}

	if (method == "ping") {
		r_immediate_reply = build_rpc_result_raw(id_json, "{}");
		return;
	}

	if (method == "initialize") {
		r_initialized = true;
		String req_ver = params.get("protocolVersion", "");
		String chosen = SUPPORTED_MCP_VERSIONS[0];
		for (const char *v : SUPPORTED_MCP_VERSIONS) {
			if (req_ver == String(v)) {
				chosen = req_ver;
				break;
			}
		}
		Dictionary res;
		res["protocolVersion"] = chosen;
		Dictionary caps;
		Dictionary tools_cap;
		tools_cap["listChanged"] = false;
		caps["tools"] = tools_cap;
		res["capabilities"] = caps;
		Dictionary info;
		info["name"] = "flintwake-agent-bridge";
		info["version"] = String(GODOT_VERSION_FULL_BUILD);
		res["serverInfo"] = info;
		CharString utf8 = JSON::stringify(res, "", false).utf8();
		r_immediate_reply = build_rpc_result_raw(id_json, std::string(utf8.get_data(), static_cast<size_t>(utf8.length())));
		return;
	}

	if (!r_initialized) {
		r_immediate_reply = build_rpc_error_raw(id_json, -32002, "Server not initialized: call initialize first");
		return;
	}

	if (method == "tools/list") {
		r_immediate_reply = build_rpc_result_raw(id_json, cached_tools_list_json);
		return;
	}

	if (method == "tools/call") {
		Variant name_v = params.get("name", Variant());
		if (name_v.get_type() != Variant::STRING || !AgentCommands::is_known_tool(String(name_v))) {
			r_immediate_reply = build_rpc_error_raw(id_json, -32602, vformat("Unknown tool '%s'", String(name_v)));
			return;
		}
		String tool_name = name_v;
		Dictionary args;
		if (params.has("arguments")) {
			if (params["arguments"].get_type() != Variant::DICTIONARY) {
				r_immediate_reply = build_rpc_error_raw(id_json, -32602, "Invalid params: 'arguments' must be a JSON object");
				return;
			}
			args = params["arguments"];
		}

		if (AgentCommands::is_io_thread_tool(tool_name)) {
			bool is_err = false;
			Dictionary payload = AgentCommands::execute_io_thread_tool(tool_name, args, is_err);
			Dictionary content_item;
			content_item["type"] = "text";
			content_item["text"] = JSON::stringify(payload, "", false);
			Array content;
			content.push_back(content_item);
			Dictionary res;
			res["content"] = content;
			res["isError"] = is_err;
			CharString utf8 = JSON::stringify(res, "", false).utf8();
			r_immediate_reply = build_rpc_result_raw(id_json, std::string(utf8.get_data(), static_cast<size_t>(utf8.length())));
			return;
		}

		AgentPendingRequest req;
		req.client_id = p_client_id;
		req.client_gen = p_client_gen;
		req.id_json = id_json;
		req.tool_name = tool_name;
		req.arguments = args;

		int err_code = 0;
		String err_msg;
		if (bridge->enqueue_tool_call(std::move(req), err_code, err_msg)) {
			r_waiting++;
		} else {
			r_immediate_reply = build_rpc_error_raw(id_json, err_code, err_msg);
		}
		return;
	}

	r_immediate_reply = build_rpc_error_raw(id_json, -32601, vformat("Method not found: '%s'", method));
}

void McpSocketServer::io_thread_main() {
#if FLINTWAKE_MCP_UNIX
	struct ClientConn {
		int fd = -1;
		uint64_t id = 0;
		uint64_t gen = 0;
		bool initialized = false;
		bool peer_eof = false;
		bool close_after_write = false;
		std::string in_buf;
		std::string out_buf;
		size_t out_off = 0;
		std::chrono::steady_clock::time_point write_start;
		bool writing = false;
		int waiting = 0; // Calls that the main thread still has to answer.

		size_t out_pending() const { return out_buf.size() - out_off; }
		void append_out(const std::string &p_data, std::chrono::steady_clock::time_point p_now) {
			if (out_pending() == 0) {
				out_buf.clear();
				out_off = 0;
				write_start = p_now;
				writing = true;
			}
			out_buf.append(p_data);
		}
		void compact_out() {
			if (out_off == out_buf.size()) {
				out_buf.clear();
				out_off = 0;
				writing = false;
			} else if (out_off > 65536 && out_off * 2 >= out_buf.size()) {
				out_buf.erase(0, out_off);
				out_off = 0;
			}
		}
	};

	std::vector<ClientConn> clients;
	uint64_t next_client_id = 1;
	uint64_t next_gen = 1;
	bool unexpected_exit = false;

	auto drain_out_queue = [&](std::chrono::steady_clock::time_point p_now) {
		std::deque<OutboundMsg> batch;
		{
			std::lock_guard<std::mutex> lock(out_mutex);
			batch.swap(out_queue);
		}
		for (OutboundMsg &m : batch) {
			for (ClientConn &c : clients) {
				if (c.id == m.client_id && c.gen == m.client_gen) {
					c.waiting--;
					if (c.out_pending() + m.payload.size() > OUT_HARD_CAP_BYTES) {
						c.append_out(build_rpc_error_raw(m.id_json, -32603, vformat("The answer is too large (%.1f MiB, at most %d MiB). Ask for less.", m.payload.size() / 1048576.0, int(OUT_HARD_CAP_BYTES / 1048576))), p_now);
					} else {
						c.append_out(m.payload, p_now);
					}
					break;
				}
			}
		}
	};

	while (!stop_requested.load(std::memory_order_acquire)) {
		auto now = std::chrono::steady_clock::now();
		drain_out_queue(now);

		std::vector<struct pollfd> pfds;
		pfds.reserve(2 + clients.size());
		pfds.push_back(pollfd{ wake_pipe[0], POLLIN, 0 });
		pfds.push_back(pollfd{ listen_fd, POLLIN, 0 });
		for (const ClientConn &c : clients) {
			short ev = 0;
			// Apply outbound backpressure: pause reading while out_buf exceeds high-water mark.
			if (!c.peer_eof && !c.close_after_write && c.out_pending() < OUT_HIGH_WATER_BYTES) {
				ev |= POLLIN;
			}
			if (c.out_pending() > 0) {
				ev |= POLLOUT;
			}
			pfds.push_back(pollfd{ c.fd, ev, 0 });
		}

		int pr = ::poll(pfds.data(), static_cast<nfds_t>(pfds.size()), 100);
		if (pr < 0) {
			if (errno == EINTR) {
				continue;
			}
			unexpected_exit = true;
			break;
		}

		if (pfds[0].revents & POLLIN) {
			char tmp[64];
			while (::read(wake_pipe[0], tmp, sizeof(tmp)) > 0) {
			}
		}

		if (pfds[1].revents & POLLIN) {
			for (;;) {
#if defined(__linux__)
				int cfd = ::accept4(listen_fd, nullptr, nullptr, SOCK_CLOEXEC | SOCK_NONBLOCK);
#else
				int cfd = ::accept(listen_fd, nullptr, nullptr);
				if (cfd >= 0) {
					::fcntl(cfd, F_SETFD, FD_CLOEXEC);
					::fcntl(cfd, F_SETFL, O_NONBLOCK);
				}
#endif
				if (cfd < 0) {
					if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) {
						break;
					}
					if (errno == EMFILE || errno == ENFILE) {
						std::this_thread::sleep_for(std::chrono::milliseconds(50));
					}
					break;
				}
#ifdef __APPLE__
				int one = 1;
				::setsockopt(cfd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
#endif
				if (!check_peer_same_uid(cfd) || clients.size() >= MAX_CLIENTS) {
					::close(cfd);
					continue;
				}
				ClientConn cc;
				cc.fd = cfd;
				cc.id = next_client_id++;
				cc.gen = next_gen++;
				clients.push_back(std::move(cc));
			}
		}

		now = std::chrono::steady_clock::now();
		for (int i = static_cast<int>(clients.size()) - 1; i >= 0; i--) {
			const size_t pfd_idx = 2 + static_cast<size_t>(i);
			if (pfd_idx >= pfds.size()) {
				continue;
			}
			ClientConn &c = clients[static_cast<size_t>(i)];
			bool drop = false;
			short rev = pfds[pfd_idx].revents;

			if (rev & (POLLERR | POLLNVAL)) {
				drop = true;
			}

			if (!drop && (rev & POLLIN)) {
				char buf[8192];
				for (;;) {
					ssize_t n = ::recv(c.fd, buf, sizeof(buf), 0);
					if (n > 0) {
						c.in_buf.append(buf, static_cast<size_t>(n));
						// Parse complete lines immediately so per-line 4 MiB limit is accurate even for pipelined bursts.
						size_t nl = 0;
						while (!c.close_after_write && c.out_pending() < OUT_HIGH_WATER_BYTES && (nl = c.in_buf.find('\n')) != std::string::npos) {
							if (nl > MAX_LINE_BYTES) {
								c.append_out(build_rpc_error_raw("null", -32600, "Message exceeds 4 MiB line limit"), now);
								c.close_after_write = true;
								c.in_buf.clear();
								break;
							}
							std::string line = c.in_buf.substr(0, nl);
							c.in_buf.erase(0, nl + 1);
							if (!line.empty() && line.back() == '\r') {
								line.pop_back();
							}
							std::string reply;
							handle_json_line(c.id, c.gen, c.initialized, c.waiting, line, reply);
							if (!reply.empty()) {
								if (c.out_pending() + reply.size() > OUT_HARD_CAP_BYTES) {
									c.close_after_write = true;
									break;
								}
								c.append_out(reply, now);
							}
						}
						if (!c.close_after_write && c.in_buf.size() > MAX_LINE_BYTES) {
							c.append_out(build_rpc_error_raw("null", -32600, "Message exceeds 4 MiB line limit"), now);
							c.close_after_write = true;
							c.in_buf.clear();
							break;
						}
						if (c.close_after_write || c.out_pending() >= OUT_HIGH_WATER_BYTES) {
							break;
						}
					} else if (n == 0) {
						// Half-close (e.g. nc -N): process any remaining complete lines. The connection closes once all calls are answered.
						c.peer_eof = true;
						size_t nl = 0;
						while (!c.close_after_write && (nl = c.in_buf.find('\n')) != std::string::npos) {
							std::string line = c.in_buf.substr(0, nl);
							c.in_buf.erase(0, nl + 1);
							if (!line.empty() && line.back() == '\r') {
								line.pop_back();
							}
							std::string reply;
							handle_json_line(c.id, c.gen, c.initialized, c.waiting, line, reply);
							if (!reply.empty()) {
								c.append_out(reply, now);
							}
						}
						break;
					} else {
						if (errno == EAGAIN || errno == EWOULDBLOCK) {
							break;
						}
						if (errno == EINTR) {
							continue;
						}
						drop = true;
						break;
					}
				}
			}

			// Also continue draining buffered lines if backpressure eased.
			if (!drop && !c.close_after_write && !c.in_buf.empty() && c.out_pending() < OUT_HIGH_WATER_BYTES) {
				size_t nl = 0;
				while (!c.close_after_write && c.out_pending() < OUT_HIGH_WATER_BYTES && (nl = c.in_buf.find('\n')) != std::string::npos) {
					std::string line = c.in_buf.substr(0, nl);
					c.in_buf.erase(0, nl + 1);
					if (!line.empty() && line.back() == '\r') {
						line.pop_back();
					}
					std::string reply;
					handle_json_line(c.id, c.gen, c.initialized, c.waiting, line, reply);
					if (!reply.empty()) {
						c.append_out(reply, now);
					}
				}
			}

			if (!drop && c.out_pending() > 0) {
				while (c.out_pending() > 0) {
					int flags = 0;
#ifdef MSG_NOSIGNAL
					flags |= MSG_NOSIGNAL;
#endif
					ssize_t n = ::send(c.fd, c.out_buf.data() + c.out_off, c.out_pending(), flags);
					if (n > 0) {
						c.out_off += static_cast<size_t>(n);
						c.write_start = now;
					} else if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
						auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(now - c.write_start).count();
						if (elapsed > WRITE_DEADLINE_MS) {
							drop = true;
						}
						break;
					} else if (n < 0 && errno == EINTR) {
						continue;
					} else {
						drop = true;
						break;
					}
				}
				c.compact_out();
			}

			if (!drop && (c.close_after_write || (c.peer_eof && c.waiting == 0) || (rev & POLLHUP)) && c.out_pending() == 0) {
				drop = true;
			}

			if (drop) {
				::close(c.fd);
				clients.erase(clients.begin() + i);
			}
		}
	}

	// Append final engine_exiting messages into each client's out_buf and flush cleanly with a bounded deadline.
	auto flush_deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(SHUTDOWN_FLUSH_MS);
	drain_out_queue(std::chrono::steady_clock::now());
	while (std::chrono::steady_clock::now() < flush_deadline) {
		bool any_pending = false;
		for (ClientConn &c : clients) {
			if (c.out_pending() > 0) {
				any_pending = true;
				int flags = 0;
#ifdef MSG_NOSIGNAL
				flags |= MSG_NOSIGNAL;
#endif
				ssize_t n = ::send(c.fd, c.out_buf.data() + c.out_off, c.out_pending(), flags);
				if (n > 0) {
					c.out_off += static_cast<size_t>(n);
					c.compact_out();
				}
			}
		}
		if (!any_pending) {
			break;
		}
		std::this_thread::sleep_for(std::chrono::milliseconds(5));
	}
	for (ClientConn &c : clients) {
		::close(c.fd);
	}
	clients.clear();

	running.store(false, std::memory_order_release);
	if (unexpected_exit && bridge) {
		bridge->notify_io_thread_exited();
	}
#endif
}
