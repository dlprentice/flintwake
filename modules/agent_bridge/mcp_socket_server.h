/**************************************************************************/
/*  mcp_socket_server.h                                                   */
/**************************************************************************/
/* Copyright (c) 2026-present Flintwake Engine contributors.              */
/* Distributed under the MIT license (see LICENSE.txt).                   */
/**************************************************************************/

#pragma once

#include "core/error/error_list.h"
#include "core/string/ustring.h"

#include <atomic>
#include <cstdint>
#include <deque>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

class AgentBridge;

class McpSocketServer {
private:
	struct OutboundMsg {
		uint64_t client_id = 0;
		uint64_t client_gen = 0;
		std::string id_json;
		std::string payload;
	};

	AgentBridge *bridge = nullptr;
	String socket_path;
	String lock_path;
	int listen_fd = -1;
	int lock_fd = -1;
	int wake_pipe[2] = { -1, -1 };
	uint64_t bound_dev = 0;
	uint64_t bound_ino = 0;
	bool bound_inode_valid = false;

	std::atomic<bool> running{ false };
	std::atomic<bool> stop_requested{ false };
	std::thread io_thread;

	std::mutex out_mutex;
	std::deque<OutboundMsg> out_queue;

	std::string cached_tools_list_json;

	void wake_io_thread();
	void io_thread_main();
	void handle_json_line(uint64_t p_client_id, uint64_t p_client_gen, bool &r_initialized, int &r_waiting, const std::string &p_line, std::string &r_immediate_reply);

public:
	Error start(AgentBridge *p_bridge, const String &p_socket_path);
	void stop();
	bool is_running() const { return running.load(std::memory_order_acquire); }

	// Thread-safe: called from main thread or worker threads to send an async JSON-RPC reply.
	void post_reply(uint64_t p_client_id, uint64_t p_client_gen, const std::string &p_id_json, std::string &&p_json_line);

	McpSocketServer() = default;
	~McpSocketServer();
};
