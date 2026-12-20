/**************************************************************************/
/*  godot_linuxbsd.cpp                                                    */
/**************************************************************************/
/*                         This file is part of:                          */
/*                             GODOT ENGINE                               */
/*                        https://godotengine.org                         */
/**************************************************************************/
/* Copyright (c) 2014-present Godot Engine contributors (see AUTHORS.md). */
/* Copyright (c) 2007-2014 Juan Linietsky, Ariel Manzur.                  */
/*                                                                        */
/* Permission is hereby granted, free of charge, to any person obtaining  */
/* a copy of this software and associated documentation files (the        */
/* "Software"), to deal in the Software without restriction, including    */
/* without limitation the rights to use, copy, modify, merge, publish,    */
/* distribute, sublicense, and/or sell copies of the Software, and to     */
/* permit persons to whom the Software is furnished to do so, subject to  */
/* the following conditions:                                              */
/*                                                                        */
/* The above copyright notice and this permission notice shall be         */
/* included in all copies or substantial portions of the Software.        */
/*                                                                        */
/* THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,        */
/* EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF     */
/* MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. */
/* IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY   */
/* CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT,   */
/* TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE      */
/* SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.                 */
/**************************************************************************/

#include "os_linuxbsd.h"

#include "core/profiling/profiling.h"
#include "main/main.h"

#include <sys/stat.h>
#include <unistd.h>

#include <cerrno>
#include <clocale>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

#if defined(ASAN_ENABLED)
#include <sys/resource.h>
#endif

#if defined(__x86_64) || defined(__x86_64__)
void __cpuid(int *r_cpuinfo, int p_info) {
	// Note: Some compilers have a buggy `__cpuid` intrinsic, using inline assembly (based on LLVM-20 implementation) instead.
	__asm__ __volatile__(
			"xchgq %%rbx, %q1;"
			"cpuid;"
			"xchgq %%rbx, %q1;"
			: "=a"(r_cpuinfo[0]), "=r"(r_cpuinfo[1]), "=c"(r_cpuinfo[2]), "=d"(r_cpuinfo[3])
			: "0"(p_info));
}
#endif

// For export templates, add a section; the exporter will patch it to enclose
// the data appended to the executable (bundled PCK).
#if !defined(TOOLS_ENABLED) && defined(__GNUC__)
static const char dummy[8] __attribute__((section("pck"), used)) = { 0 };

// Dummy function to prevent LTO from discarding "pck" section.
extern "C" const char *pck_section_dummy_call() __attribute__((used));
extern "C" const char *pck_section_dummy_call() {
	return &dummy[0];
}
#endif

static bool _fw_mkdir_p_unix(const std::string &p_dir, mode_t p_mode, bool p_check_leaf_no_symlink = false) {
	if (p_dir.empty()) {
		return false;
	}
	std::string cur;
	size_t i = 0;
	if (p_dir[0] == '/') {
		cur = "/";
		while (i < p_dir.size() && p_dir[i] == '/') {
			i++;
		}
	}
	while (i <= p_dir.size()) {
		size_t next = p_dir.find('/', i);
		std::string seg = (next == std::string::npos) ? p_dir.substr(i) : p_dir.substr(i, next - i);
		if (!seg.empty()) {
			if (!cur.empty() && cur.back() != '/') {
				cur.push_back('/');
			}
			cur += seg;
			const bool is_leaf = (cur == p_dir);
			if (::mkdir(cur.c_str(), p_mode) != 0) {
				if (errno != EEXIST) {
					return false;
				}
				struct stat st = {};
				const int rc = (p_check_leaf_no_symlink && is_leaf) ? ::lstat(cur.c_str(), &st) : ::stat(cur.c_str(), &st);
				if (rc != 0 || !S_ISDIR(st.st_mode)) {
					return false;
				}
				if (p_check_leaf_no_symlink && is_leaf && (S_ISLNK(st.st_mode) || st.st_uid != ::getuid() || (st.st_mode & 0022) != 0)) {
					return false;
				}
			}
		}
		if (next == std::string::npos) {
			break;
		}
		i = next + 1;
	}
	struct stat final_st = {};
	if (p_check_leaf_no_symlink) {
		return ::lstat(p_dir.c_str(), &final_st) == 0 && S_ISDIR(final_st.st_mode) && !S_ISLNK(final_st.st_mode) && final_st.st_uid == ::getuid() && (final_st.st_mode & 0022) == 0;
	}
	return ::stat(p_dir.c_str(), &final_st) == 0 && S_ISDIR(final_st.st_mode);
}

static bool _fw_apply_isolated_xdg(int &r_argc, char **&r_argv, std::vector<char *> &r_filtered_argv) {
	bool found = false;
	std::string raw_dir;
	bool after_sentinel = false;

	r_filtered_argv.clear();
	r_filtered_argv.reserve(static_cast<size_t>(r_argc) + 1);
	if (r_argc > 0) {
		r_filtered_argv.push_back(r_argv[0]);
	}

	for (int i = 1; i < r_argc; i++) {
		const char *a = r_argv[i];
		if (!after_sentinel) {
			if (std::strcmp(a, "--") == 0 || std::strcmp(a, "++") == 0) {
				after_sentinel = true;
				r_filtered_argv.push_back(r_argv[i]);
				continue;
			}
			if (std::strcmp(a, "--isolated-xdg") == 0) {
				if (found) {
					fprintf(stderr, "Error: --isolated-xdg may only be specified once.\n");
					return false;
				}
				if (i + 1 >= r_argc) {
					fprintf(stderr, "Error: --isolated-xdg requires a non-empty directory argument.\n");
					return false;
				}
				const char *val = r_argv[++i];
				if (!val || val[0] == '\0' || val[0] == '-' || std::strcmp(val, "++") == 0) {
					fprintf(stderr, "Error: --isolated-xdg requires a non-empty directory argument (use --isolated-xdg=<dir> if name starts with '-').\n");
					return false;
				}
				raw_dir = val;
				found = true;
				continue;
			}
			constexpr const char PREFIX[] = "--isolated-xdg=";
			constexpr size_t PREFIX_LEN = sizeof(PREFIX) - 1;
			if (std::strncmp(a, PREFIX, PREFIX_LEN) == 0) {
				if (found) {
					fprintf(stderr, "Error: --isolated-xdg may only be specified once.\n");
					return false;
				}
				const char *val = a + PREFIX_LEN;
				if (val[0] == '\0') {
					fprintf(stderr, "Error: --isolated-xdg= requires a non-empty directory argument.\n");
					return false;
				}
				raw_dir = val;
				found = true;
				continue;
			}
		}
		r_filtered_argv.push_back(r_argv[i]);
	}

	if (!found) {
		return true;
	}

	std::string abs_dir;
	if (raw_dir[0] == '/') {
		abs_dir = raw_dir;
	} else {
		char *cwd_buf = ::getcwd(nullptr, 0);
		if (!cwd_buf) {
			fprintf(stderr, "Error: failed to resolve current working directory for --isolated-xdg '%s' (errno=%d).\n", raw_dir.c_str(), errno);
			return false;
		}
		abs_dir = std::string(cwd_buf);
		::free(cwd_buf);
		if (!abs_dir.empty() && abs_dir.back() != '/') {
			abs_dir.push_back('/');
		}
		abs_dir += raw_dir;
	}
	while (abs_dir.size() > 1 && abs_dir.back() == '/') {
		abs_dir.pop_back();
	}
	{
		const size_t last_slash = abs_dir.rfind('/');
		const std::string leaf = (last_slash == std::string::npos) ? abs_dir : abs_dir.substr(last_slash + 1);
		if (leaf == "." || leaf == "..") {
			fprintf(stderr, "Error: --isolated-xdg directory '%s' must not end with '.' or '..'.\n", raw_dir.c_str());
			return false;
		}
	}

	if (!_fw_mkdir_p_unix(abs_dir, 0700, true)) {
		fprintf(stderr, "Error: --isolated-xdg base directory '%s' must be a real user-owned non-group/world-writable directory (not a symlink; errno=%d).\n", abs_dir.c_str(), errno);
		return false;
	}
	char *real_buf = ::realpath(abs_dir.c_str(), nullptr);
	if (!real_buf) {
		fprintf(stderr, "Error: realpath failed for --isolated-xdg directory '%s' (errno=%d).\n", abs_dir.c_str(), errno);
		return false;
	}
	abs_dir = real_buf;
	::free(real_buf);
	while (abs_dir.size() > 1 && abs_dir.back() == '/') {
		abs_dir.pop_back();
	}

	const std::string cfg_dir = abs_dir + "/config";
	const std::string data_dir = abs_dir + "/data";
	const std::string cache_dir = abs_dir + "/cache";
	if (!_fw_mkdir_p_unix(cfg_dir, 0700, true) || !_fw_mkdir_p_unix(data_dir, 0700, true) || !_fw_mkdir_p_unix(cache_dir, 0700, true)) {
		fprintf(stderr, "Error: --isolated-xdg subdirectories under '%s' must be real user-owned directories (not symlinks; errno=%d).\n", abs_dir.c_str(), errno);
		return false;
	}

	if (::setenv("XDG_CONFIG_HOME", cfg_dir.c_str(), 1) != 0 ||
			::setenv("XDG_DATA_HOME", data_dir.c_str(), 1) != 0 ||
			::setenv("XDG_CACHE_HOME", cache_dir.c_str(), 1) != 0) {
		fprintf(stderr, "Error: failed to set XDG environment variables for --isolated-xdg '%s' (errno=%d).\n", abs_dir.c_str(), errno);
		return false;
	}

	r_filtered_argv.push_back(nullptr);
	r_argc = static_cast<int>(r_filtered_argv.size()) - 1;
	r_argv = r_filtered_argv.data();
	return true;
}

int main(int argc, char *argv[]) {
#if defined(__x86_64) || defined(__x86_64__)
	int cpuinfo[4];
	__cpuid(cpuinfo, 0x01);

	if (!(cpuinfo[2] & (1 << 20))) {
		printf("A CPU with SSE4.2 instruction set support is required.\n");

		int ret = system("zenity --warning --title \"Godot Engine\" --text \"A CPU with SSE4.2 instruction set support is required.\" 2> /dev/null");
		if (ret != 0) {
			ret = system("kdialog --title \"Godot Engine\" --sorry \"A CPU with SSE4.2 instruction set support is required.\" 2> /dev/null");
		}
		if (ret != 0) {
			ret = system("Xdialog --title \"Godot Engine\" --msgbox \"A CPU with SSE4.2 instruction set support is required.\" 0 0 2> /dev/null");
		}
		if (ret != 0) {
			ret = system("xmessage -center -title \"Godot Engine\" \"A CPU with SSE4.2 instruction set support is required.\" 2> /dev/null");
		}
		abort();
	}
#endif

#if defined(ASAN_ENABLED)
	// Note: Set stack size to be at least 30 MB (vs 8 MB default) to avoid overflow, address sanitizer can increase stack usage up to 3 times.
	struct rlimit stack_lim = { 0x1E00000, 0x1E00000 };
	setrlimit(RLIMIT_STACK, &stack_lim);
#endif

	std::vector<char *> filtered_argv;
	if (!_fw_apply_isolated_xdg(argc, argv, filtered_argv)) {
		return EXIT_FAILURE;
	}

	godot_init_profiler();

	OS_LinuxBSD os;

	setlocale(LC_CTYPE, "");

	// We must override main when testing is enabled
	TEST_MAIN_OVERRIDE

	char *cwd = (char *)malloc(PATH_MAX);
	ERR_FAIL_NULL_V(cwd, ERR_OUT_OF_MEMORY);
	char *ret = getcwd(cwd, PATH_MAX);

	Error err = Main::setup(argv[0], argc - 1, &argv[1]);

	if (err != OK) {
		free(cwd);
		if (err == ERR_HELP) { // Returned by --help and --version, so success.
			return EXIT_SUCCESS;
		}
		return EXIT_FAILURE;
	}

	if (Main::start() == EXIT_SUCCESS) {
		os.run();
	} else {
		os.set_exit_code(EXIT_FAILURE);
	}
	Main::cleanup();

	if (ret) { // Previous getcwd was successful
		if (chdir(cwd) != 0) {
			ERR_PRINT("Couldn't return to previous working directory.");
		}
	}
	free(cwd);

	godot_cleanup_profiler();
	return os.get_exit_code();
}
