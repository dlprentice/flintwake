/**************************************************************************/
/*  godot_windows.cpp                                                     */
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

#include "os_windows.h"

#include "core/profiling/profiling.h"
#include "main/main.h"

#include <clocale>
#include <cstdio>
#include <cstdlib>
#include <cwchar>
#include <string>
#include <vector>

// For export templates, add a section; the exporter will patch it to enclose
// the data appended to the executable (bundled PCK).
#ifndef TOOLS_ENABLED
#if defined _MSC_VER
#pragma section("pck", read)
__declspec(allocate("pck")) static char dummy[8] = { 0 };

// Dummy function to prevent LTO from discarding "pck" section.
extern "C" char *__cdecl pck_section_dummy_call() {
	return &dummy[0];
}
#if defined _AMD64_
#pragma comment(linker, "/include:pck_section_dummy_call")
#elif defined _X86_
#pragma comment(linker, "/include:_pck_section_dummy_call")
#endif

#elif defined __GNUC__
static const char dummy[8] __attribute__((section("pck"), used)) = { 0 };
#endif
#endif

char *wc_to_utf8(const wchar_t *wc) {
	int ulen = WideCharToMultiByte(CP_UTF8, 0, wc, -1, nullptr, 0, nullptr, nullptr);
	char *ubuf = new char[ulen + 1];
	WideCharToMultiByte(CP_UTF8, 0, wc, -1, ubuf, ulen, nullptr, nullptr);
	ubuf[ulen] = 0;
	return ubuf;
}

static bool _fw_win_check_not_reparse(const std::wstring &p_dir) {
	HANDLE h = ::CreateFileW(p_dir.c_str(), 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
			nullptr, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
	if (h == INVALID_HANDLE_VALUE) {
		return false;
	}
	FILE_ATTRIBUTE_TAG_INFO info = {};
	const BOOL ok = ::GetFileInformationByHandleEx(h, FileAttributeTagInfo, &info, sizeof(info));
	::CloseHandle(h);
	if (!ok || (info.FileAttributes & FILE_ATTRIBUTE_DIRECTORY) == 0) {
		return false;
	}
	if ((info.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 && IsReparseTagNameSurrogate(info.ReparseTag) != 0) {
		return false;
	}
	return true;
}

static void _fw_win_trim_trailing_seps(std::wstring &r_path) {
	auto is_ascii_alpha = [](wchar_t p_ch) -> bool {
		return (p_ch >= L'A' && p_ch <= L'Z') || (p_ch >= L'a' && p_ch <= L'z');
	};
	size_t min_len = 0;
	if (r_path.size() >= 8 && _wcsnicmp(r_path.c_str(), L"\\\\?\\UNC\\", 8) == 0) {
		const size_t srv_sep = r_path.find_first_of(L"\\/", 8);
		const size_t shr_sep = (srv_sep != std::wstring::npos) ? r_path.find_first_of(L"\\/", srv_sep + 1) : std::wstring::npos;
		min_len = (shr_sep != std::wstring::npos) ? (shr_sep + 1) : 8;
	} else if (r_path.size() >= 7 && (r_path.compare(0, 4, L"\\\\?\\") == 0 || r_path.compare(0, 4, L"\\\\.\\") == 0) && is_ascii_alpha(r_path[4]) && r_path[5] == L':' && (r_path[6] == L'\\' || r_path[6] == L'/')) {
		min_len = 7;
	} else if (r_path.size() >= 2 && r_path[0] == L'\\' && r_path[1] == L'\\') {
		const size_t srv_sep = r_path.find_first_of(L"\\/", 2);
		const size_t shr_sep = (srv_sep != std::wstring::npos) ? r_path.find_first_of(L"\\/", srv_sep + 1) : std::wstring::npos;
		min_len = (shr_sep != std::wstring::npos) ? (shr_sep + 1) : 2;
	} else if (r_path.size() >= 3 && is_ascii_alpha(r_path[0]) && r_path[1] == L':' && (r_path[2] == L'\\' || r_path[2] == L'/')) {
		min_len = 3;
	} else if (!r_path.empty() && (r_path[0] == L'\\' || r_path[0] == L'/')) {
		min_len = 1;
	}
	while (r_path.size() > min_len && (r_path.back() == L'\\' || r_path.back() == L'/')) {
		r_path.pop_back();
	}
}

static bool _fw_mkdir_p_win(const std::wstring &p_dir, bool p_check_leaf_no_reparse = false) {
	if (p_dir.empty()) {
		return false;
	}
	std::wstring norm = p_dir;
	for (wchar_t &c : norm) {
		if (c == L'/') {
			c = L'\\';
		}
	}
	_fw_win_trim_trailing_seps(norm);
	size_t i = 0;
	std::wstring cur;
	if (norm.size() >= 7 && norm.compare(0, 4, L"\\\\?\\") == 0 &&
			((norm[4] >= L'A' && norm[4] <= L'Z') || (norm[4] >= L'a' && norm[4] <= L'z')) && norm[5] == L':' && norm[6] == L'\\') {
		cur = norm.substr(0, 7);
		i = 7;
	} else if (norm.size() >= 3 && ((norm[0] >= L'A' && norm[0] <= L'Z') || (norm[0] >= L'a' && norm[0] <= L'z')) && norm[1] == L':' && norm[2] == L'\\') {
		cur = norm.substr(0, 3);
		i = 3;
	} else if (norm.size() >= 2 && norm[0] == L'\\' && norm[1] == L'\\') {
		// UNC root \\server\share or \\?\UNC\server\share
		size_t scan = (norm.size() >= 8 && _wcsnicmp(norm.c_str(), L"\\\\?\\UNC\\", 8) == 0) ? 8 : 2;
		size_t s1 = norm.find(L'\\', scan);
		if (s1 == std::wstring::npos) {
			return false;
		}
		size_t s2 = norm.find(L'\\', s1 + 1);
		if (s2 == std::wstring::npos) {
			cur = norm;
			i = norm.size();
		} else {
			cur = norm.substr(0, s2 + 1);
			i = s2 + 1;
		}
	}
	while (i <= norm.size()) {
		size_t next = norm.find(L'\\', i);
		std::wstring seg = (next == std::wstring::npos) ? norm.substr(i) : norm.substr(i, next - i);
		if (!seg.empty()) {
			if (!cur.empty() && cur.back() != L'\\') {
				cur.push_back(L'\\');
			}
			cur += seg;
			if (!::CreateDirectoryW(cur.c_str(), nullptr)) {
				DWORD err = ::GetLastError();
				if (err != ERROR_ALREADY_EXISTS) {
					return false;
				}
				DWORD attrs = ::GetFileAttributesW(cur.c_str());
				if (attrs == INVALID_FILE_ATTRIBUTES || (attrs & FILE_ATTRIBUTE_DIRECTORY) == 0) {
					return false;
				}
			}
		}
		if (next == std::wstring::npos) {
			break;
		}
		i = next + 1;
	}
	DWORD final_attrs = ::GetFileAttributesW(norm.c_str());
	if (final_attrs == INVALID_FILE_ATTRIBUTES || (final_attrs & FILE_ATTRIBUTE_DIRECTORY) == 0) {
		return false;
	}
	if (p_check_leaf_no_reparse && !_fw_win_check_not_reparse(norm)) {
		return false;
	}
	return true;
}

static bool _fw_apply_isolated_xdg_win(int argc, wchar_t **argv, std::vector<wchar_t *> &r_filtered_argv) {
	bool found = false;
	std::wstring raw_dir;
	bool after_sentinel = false;

	r_filtered_argv.clear();
	r_filtered_argv.reserve(static_cast<size_t>(argc) + 1);
	if (argc > 0) {
		r_filtered_argv.push_back(argv[0]);
	}

	for (int i = 1; i < argc; i++) {
		const wchar_t *a = argv[i];
		if (!after_sentinel) {
			if (wcscmp(a, L"--") == 0 || wcscmp(a, L"++") == 0) {
				after_sentinel = true;
				r_filtered_argv.push_back(argv[i]);
				continue;
			}
			if (wcscmp(a, L"--isolated-xdg") == 0) {
				if (found) {
					fwprintf(stderr, L"Error: --isolated-xdg may only be specified once.\n");
					return false;
				}
				if (i + 1 >= argc) {
					fwprintf(stderr, L"Error: --isolated-xdg requires a non-empty directory argument.\n");
					return false;
				}
				const wchar_t *val = argv[++i];
				if (!val || val[0] == L'\0' || val[0] == L'-' || wcscmp(val, L"++") == 0) {
					fwprintf(stderr, L"Error: --isolated-xdg requires a non-empty directory argument (use --isolated-xdg=<dir> if name starts with '-').\n");
					return false;
				}
				raw_dir = val;
				found = true;
				continue;
			}
			constexpr const wchar_t PREFIX[] = L"--isolated-xdg=";
			constexpr size_t PREFIX_LEN = (sizeof(PREFIX) / sizeof(wchar_t)) - 1;
			if (wcsncmp(a, PREFIX, PREFIX_LEN) == 0) {
				if (found) {
					fwprintf(stderr, L"Error: --isolated-xdg may only be specified once.\n");
					return false;
				}
				const wchar_t *val = a + PREFIX_LEN;
				if (val[0] == L'\0') {
					fwprintf(stderr, L"Error: --isolated-xdg= requires a non-empty directory argument.\n");
					return false;
				}
				raw_dir = val;
				found = true;
				continue;
			}
		}
		r_filtered_argv.push_back(argv[i]);
	}

	if (!found) {
		return true;
	}

	// Validate raw leaf BEFORE GetFullPathNameW normalizes away '.', '..', trailing '.', or trailing ' '.
	{
		std::wstring raw_trim = raw_dir;
		_fw_win_trim_trailing_seps(raw_trim);
		const size_t raw_sep = raw_trim.find_last_of(L"\\/");
		const std::wstring raw_leaf = (raw_sep == std::wstring::npos) ? raw_trim : raw_trim.substr(raw_sep + 1);
		if (raw_leaf.empty() || raw_leaf == L"." || raw_leaf == L".." || raw_leaf.back() == L'.' || raw_leaf.back() == L' ') {
			fwprintf(stderr, L"Error: --isolated-xdg directory '%ls' must not end with '.', '..', or trailing space.\n", raw_dir.c_str());
			return false;
		}
	}

	DWORD req_len = ::GetFullPathNameW(raw_dir.c_str(), 0, nullptr, nullptr);
	if (req_len == 0) {
		fwprintf(stderr, L"Error: failed to resolve --isolated-xdg directory '%ls' (winerr=%lu).\n", raw_dir.c_str(), ::GetLastError());
		return false;
	}
	std::wstring abs_dir(req_len, L'\0');
	DWORD got_len = ::GetFullPathNameW(raw_dir.c_str(), req_len, abs_dir.data(), nullptr);
	if (got_len == 0 || got_len >= req_len) {
		fwprintf(stderr, L"Error: failed to resolve --isolated-xdg directory '%ls' (winerr=%lu).\n", raw_dir.c_str(), ::GetLastError());
		return false;
	}
	abs_dir.resize(got_len);
	_fw_win_trim_trailing_seps(abs_dir);
	{
		const size_t last_sep = abs_dir.find_last_of(L"\\/");
		const std::wstring leaf = (last_sep == std::wstring::npos) ? abs_dir : abs_dir.substr(last_sep + 1);
		if (leaf.empty() || leaf == L"." || leaf == L".." || leaf.back() == L'.' || leaf.back() == L' ') {
			fwprintf(stderr, L"Error: --isolated-xdg directory '%ls' must not end with '.', '..', or trailing space.\n", raw_dir.c_str());
			return false;
		}
	}
	const std::wstring sep = (!abs_dir.empty() && (abs_dir.back() == L'\\' || abs_dir.back() == L'/')) ? L"" : L"\\";
	// On Windows, OS_Windows::get_data_path() aliases APPDATA (config); data/ is kept for layout symmetry.
	const std::wstring cfg_dir = abs_dir + sep + L"config";
	const std::wstring data_dir = abs_dir + sep + L"data";
	const std::wstring cache_dir = abs_dir + sep + L"cache";
	if (!_fw_mkdir_p_win(abs_dir, true) || !_fw_mkdir_p_win(cfg_dir, true) || !_fw_mkdir_p_win(data_dir, true) || !_fw_mkdir_p_win(cache_dir, true)) {
		fwprintf(stderr, L"Error: --isolated-xdg directories under '%ls' must be real non-reparse directories (winerr=%lu).\n", abs_dir.c_str(), ::GetLastError());
		return false;
	}

	if (!::SetEnvironmentVariableW(L"APPDATA", cfg_dir.c_str()) ||
			!::SetEnvironmentVariableW(L"LOCALAPPDATA", cache_dir.c_str()) ||
			::_wputenv_s(L"APPDATA", cfg_dir.c_str()) != 0 ||
			::_wputenv_s(L"LOCALAPPDATA", cache_dir.c_str()) != 0) {
		fwprintf(stderr, L"Error: failed to set APPDATA/LOCALAPPDATA for --isolated-xdg '%ls' (winerr=%lu).\n", abs_dir.c_str(), ::GetLastError());
		return false;
	}

	return true;
}

int widechar_main(int argc, wchar_t **argv) {
	std::vector<wchar_t *> filtered_argv;
	if (!_fw_apply_isolated_xdg_win(argc, argv, filtered_argv)) {
		return EXIT_FAILURE;
	}
	argc = static_cast<int>(filtered_argv.size());
	argv = filtered_argv.data();

	godot_init_profiler();

	// Prevent Windows from replacing the window with a "ghost" when the main
	// thread briefly stalls (e.g. during editor startup or focus transitions).
	// The ghost window intercepts click-backs, so the editor never receives
	// WM_ACTIVATEAPP and gets permanently stuck at the unfocused throttle.
	// Must be called before any window is created.
	DisableProcessWindowsGhosting();

	OS_Windows os(nullptr);

	setlocale(LC_CTYPE, "");

	char **argv_utf8 = new char *[argc];

	for (int i = 0; i < argc; ++i) {
		argv_utf8[i] = wc_to_utf8(argv[i]);
	}

	TEST_MAIN_PARAM_OVERRIDE(argc, argv_utf8)

	Error err = Main::setup(argv_utf8[0], argc - 1, &argv_utf8[1]);

	if (err != OK) {
		for (int i = 0; i < argc; ++i) {
			delete[] argv_utf8[i];
		}
		delete[] argv_utf8;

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

	for (int i = 0; i < argc; ++i) {
		delete[] argv_utf8[i];
	}
	delete[] argv_utf8;

	godot_cleanup_profiler();
	return os.get_exit_code();
}

int _main() {
	LPWSTR *wc_argv;
	int argc;
	int result;

	wc_argv = CommandLineToArgvW(GetCommandLineW(), &argc);

	if (nullptr == wc_argv) {
		wprintf(L"CommandLineToArgvW failed\n");
		return 0;
	}

	result = widechar_main(argc, wc_argv);

	LocalFree(wc_argv);
	return result;
}

int main(int argc, char **argv) {
	// override the arguments for the test handler / if symbol is provided
	// TEST_MAIN_OVERRIDE

	// _argc and _argv are ignored
	// we are going to use the WideChar version of them instead
#if defined(CRASH_HANDLER_EXCEPTION) && defined(_MSC_VER)
	__try {
		return _main();
	} __except (CrashHandlerException(GetExceptionInformation())) {
		return 1;
	}
#else
	return _main();
#endif
}

HINSTANCE godot_hinstance = nullptr;

int WINAPI WinMain(HINSTANCE hInstance, HINSTANCE hPrevInstance, LPSTR lpCmdLine, int nCmdShow) {
	godot_hinstance = hInstance;
	return main(0, nullptr);
}
