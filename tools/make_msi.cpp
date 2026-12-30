#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>

#include <msi.h>
#include <msiquery.h>
#include <objidl.h>
#include <shellapi.h>
#include <winver.h>

#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <cwctype>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <string>
#include <string_view>
#include <vector>

namespace {

constexpr wchar_t kUpgradeCode[] = L"{7C4E91A2-3B85-4D62-9F14-8A2D5E6C2026}";
constexpr wchar_t kProductCodeV100[] = L"{2F9B64C1-8E37-4A52-B719-64D1E8F31001}";
constexpr wchar_t kCompMainGuid[] = L"{5E3A81D4-7C29-4F61-9A43-2D8B7C500101}";
constexpr wchar_t kCompShortcutGuid[] = L"{5E3A81D4-7C29-4F61-9A43-2D8B7C500102}";

constexpr UINT kPidCodepage = 1;
constexpr UINT kPidTitle = 2;
constexpr UINT kPidSubject = 3;
constexpr UINT kPidAuthor = 4;
constexpr UINT kPidKeywords = 5;
constexpr UINT kPidComments = 6;
constexpr UINT kPidTemplate = 7;
constexpr UINT kPidRevNumber = 9;
constexpr UINT kPidCreateDtm = 12;
constexpr UINT kPidLastSaveDtm = 13;
constexpr UINT kPidPageCount = 14;
constexpr UINT kPidWordCount = 15;
constexpr UINT kPidAppName = 18;
constexpr UINT kPidSecurity = 19;

struct MsiHandleGuard {
  MSIHANDLE handle = 0;
  ~MsiHandleGuard() {
    if (handle != 0) {
      MsiCloseHandle(handle);
    }
  }
  MsiHandleGuard() = default;
  explicit MsiHandleGuard(MSIHANDLE h) : handle(h) {}
  MsiHandleGuard(const MsiHandleGuard&) = delete;
  MsiHandleGuard& operator=(const MsiHandleGuard&) = delete;
};

struct DirEntry {
  std::wstring rel_key;      // generic lowercase-free relative key e.g. "_internal/PIL"
  std::wstring dir_id;       // e.g. "Dir_0001"
  std::wstring parent_id;    // "INSTALLDIR" or parent dir_id
  std::wstring default_dir;  // "D00001|PIL"
  std::wstring comp_id;      // empty if dir contains 0 direct files
  std::wstring comp_guid;
  std::wstring key_path_file_id;
};

struct FileEntry {
  std::wstring file_id;
  std::wstring comp_id;
  std::wstring msi_filename;  // "SHORT|Long" or strict 8.3
  std::wstring ddf_source;    // path written into makecab .ddf
  std::wstring version;
  std::wstring language;
  uint32_t file_size = 0;
  int sequence = 0;
};

std::string wide_to_utf8(std::wstring_view w) {
  if (w.empty()) return {};
  const int n = WideCharToMultiByte(CP_UTF8, 0, w.data(), static_cast<int>(w.size()), nullptr, 0,
                                    nullptr, nullptr);
  if (n <= 0) return {};
  std::string out(static_cast<size_t>(n), '\0');
  WideCharToMultiByte(CP_UTF8, 0, w.data(), static_cast<int>(w.size()), out.data(), n, nullptr,
                      nullptr);
  return out;
}

std::wstring to_lower_copy(std::wstring_view s) {
  std::wstring out(s);
  for (wchar_t& ch : out) {
    ch = static_cast<wchar_t>(std::towlower(ch));
  }
  return out;
}

std::wstring zero_pad(int value, int width) {
  wchar_t buf[32]{};
  std::swprintf(buf, 32, L"%0*d", width, value);
  return buf;
}

std::wstring make_short_ext(const std::wstring& filename) {
  const size_t dot = filename.find_last_of(L'.');
  if (dot == std::wstring::npos || dot + 1 >= filename.size()) {
    return {};
  }
  std::wstring ext;
  for (size_t i = dot + 1; i < filename.size() && ext.size() < 3; ++i) {
    const wchar_t ch = filename[i];
    if ((ch >= L'0' && ch <= L'9') || (ch >= L'A' && ch <= L'Z')) {
      ext.push_back(ch);
    } else if (ch >= L'a' && ch <= L'z') {
      ext.push_back(static_cast<wchar_t>(ch - L'a' + L'A'));
    }
  }
  return ext.empty() ? std::wstring{} : (L"." + ext);
}

uint64_t fnv1a_64(const uint8_t* data, size_t len, uint64_t seed) {
  uint64_t h = seed;
  for (size_t i = 0; i < len; ++i) {
    h ^= static_cast<uint64_t>(data[i]);
    h *= 1099511628211ull;
  }
  return h;
}

std::wstring make_deterministic_guid(const std::string& seed_tag, const uint8_t* extra,
                                     size_t extra_len) {
  uint64_t hi = fnv1a_64(reinterpret_cast<const uint8_t*>(seed_tag.data()), seed_tag.size(),
                         14695981039346656037ull);
  uint64_t lo = fnv1a_64(reinterpret_cast<const uint8_t*>(seed_tag.data()), seed_tag.size(),
                         0x9E3779B97F4A7C15ull);
  if (extra != nullptr && extra_len > 0) {
    hi = fnv1a_64(extra, extra_len, hi);
    lo = fnv1a_64(extra, extra_len, lo ^ 0xA5A5A5A55A5A5A5Aull);
  }
  uint8_t b[16]{};
  for (int i = 0; i < 8; ++i) {
    b[i] = static_cast<uint8_t>((hi >> (56 - i * 8)) & 0xFFu);
    b[8 + i] = static_cast<uint8_t>((lo >> (56 - i * 8)) & 0xFFu);
  }
  b[6] = static_cast<uint8_t>((b[6] & 0x0Fu) | 0x50u);
  b[8] = static_cast<uint8_t>((b[8] & 0x3Fu) | 0x80u);

  wchar_t buf[48]{};
  std::swprintf(buf, 48, L"{%02X%02X%02X%02X-%02X%02X-%02X%02X-%02X%02X-%02X%02X%02X%02X%02X%02X}",
                b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7], b[8], b[9], b[10], b[11], b[12],
                b[13], b[14], b[15]);
  return buf;
}

std::wstring product_code_for_version(const std::wstring& version) {
  if (version == L"1.0.0") {
    return kProductCodeV100;
  }
  const std::string tag = "NessDan.DeadlockCoach.Product:" + wide_to_utf8(version);
  return make_deterministic_guid(tag, nullptr, 0);
}

std::wstring query_pe_file_version(const std::filesystem::path& path) {
  const std::wstring ext = to_lower_copy(path.extension().wstring());
  if (ext != L".exe" && ext != L".dll" && ext != L".pyd" && ext != L".ocx" && ext != L".sys") {
    return {};
  }
  DWORD handle = 0;
  const std::wstring path_w = path.wstring();
  const DWORD sz = GetFileVersionInfoSizeW(path_w.c_str(), &handle);
  if (sz == 0) {
    return {};
  }
  std::vector<uint8_t> buf(sz);
  if (!GetFileVersionInfoW(path_w.c_str(), 0, sz, buf.data())) {
    return {};
  }
  LPVOID val_ptr = nullptr;
  UINT val_len = 0;
  if (!VerQueryValueW(buf.data(), L"\\", &val_ptr, &val_len) || val_ptr == nullptr ||
      val_len < sizeof(VS_FIXEDFILEINFO)) {
    return {};
  }
  const auto* fi = reinterpret_cast<const VS_FIXEDFILEINFO*>(val_ptr);
  if (fi->dwSignature != 0xFEEF04BDu) {
    return {};
  }
  wchar_t out[64]{};
  std::swprintf(out, 64, L"%u.%u.%u.%u", static_cast<unsigned>(HIWORD(fi->dwFileVersionMS)),
                static_cast<unsigned>(LOWORD(fi->dwFileVersionMS)),
                static_cast<unsigned>(HIWORD(fi->dwFileVersionLS)),
                static_cast<unsigned>(LOWORD(fi->dwFileVersionLS)));
  return out;
}

bool exec_sql(MSIHANDLE db, const wchar_t* sql) {
  MsiHandleGuard view;
  UINT rc = MsiDatabaseOpenViewW(db, sql, &view.handle);
  if (rc != ERROR_SUCCESS) {
    std::wcerr << L"[make_msi] MsiDatabaseOpenViewW failed (" << rc << L") for SQL:\n  " << sql
               << L"\n";
    return false;
  }
  rc = MsiViewExecute(view.handle, 0);
  if (rc != ERROR_SUCCESS) {
    std::wcerr << L"[make_msi] MsiViewExecute failed (" << rc << L") for SQL:\n  " << sql << L"\n";
    return false;
  }
  return true;
}

bool insert_stream_row(MSIHANDLE db, const wchar_t* select_sql, const wchar_t* key_name,
                       const std::filesystem::path& file_path) {
  MsiHandleGuard view;
  UINT rc = MsiDatabaseOpenViewW(db, select_sql, &view.handle);
  if (rc != ERROR_SUCCESS || MsiViewExecute(view.handle, 0) != ERROR_SUCCESS) {
    std::wcerr << L"[make_msi] Stream view failed (" << rc << L"): " << select_sql << L"\n";
    return false;
  }
  MsiHandleGuard rec(MsiCreateRecord(2));
  if (rec.handle == 0) return false;
  MsiRecordSetStringW(rec.handle, 1, key_name);
  const std::wstring abs_str = std::filesystem::absolute(file_path).wstring();
  rc = MsiRecordSetStreamW(rec.handle, 2, abs_str.c_str());
  if (rc != ERROR_SUCCESS) {
    std::wcerr << L"[make_msi] MsiRecordSetStreamW failed (" << rc << L") for " << abs_str << L"\n";
    return false;
  }
  rc = MsiViewModify(view.handle, MSIMODIFY_INSERT, rec.handle);
  if (rc != ERROR_SUCCESS) {
    std::wcerr << L"[make_msi] MsiViewModify(INSERT) failed (" << rc << L") for " << key_name
               << L"\n";
    return false;
  }
  return true;
}

bool insert_property(MSIHANDLE db, const wchar_t* prop, const std::wstring& val) {
  MsiHandleGuard view;
  UINT rc = MsiDatabaseOpenViewW(db, L"SELECT `Property`, `Value` FROM `Property`", &view.handle);
  if (rc != ERROR_SUCCESS || MsiViewExecute(view.handle, 0) != ERROR_SUCCESS) return false;
  MsiHandleGuard rec(MsiCreateRecord(2));
  MsiRecordSetStringW(rec.handle, 1, prop);
  MsiRecordSetStringW(rec.handle, 2, val.c_str());
  rc = MsiViewModify(view.handle, MSIMODIFY_INSERT, rec.handle);
  if (rc != ERROR_SUCCESS) {
    std::wcerr << L"[make_msi] Failed inserting Property " << prop << L" (rc=" << rc << L")\n";
    return false;
  }
  return true;
}

bool insert_sequence(MSIHANDLE db, const wchar_t* table, const wchar_t* action,
                     const wchar_t* condition, int seq) {
  std::wstring sql = L"SELECT `Action`, `Condition`, `Sequence` FROM `";
  sql += table;
  sql += L"`";
  MsiHandleGuard view;
  UINT rc = MsiDatabaseOpenViewW(db, sql.c_str(), &view.handle);
  if (rc != ERROR_SUCCESS || MsiViewExecute(view.handle, 0) != ERROR_SUCCESS) return false;
  MsiHandleGuard rec(MsiCreateRecord(3));
  MsiRecordSetStringW(rec.handle, 1, action);
  if (condition != nullptr && condition[0] != L'\0') {
    MsiRecordSetStringW(rec.handle, 2, condition);
  }
  MsiRecordSetInteger(rec.handle, 3, seq);
  rc = MsiViewModify(view.handle, MSIMODIFY_INSERT, rec.handle);
  if (rc != ERROR_SUCCESS) {
    std::wcerr << L"[make_msi] Failed inserting " << table << L"." << action << L" (rc=" << rc
               << L")\n";
    return false;
  }
  return true;
}

bool run_makecab(const std::filesystem::path& temp_dir, const std::filesystem::path& working_dir,
                 const std::vector<FileEntry>& files, std::filesystem::path& out_cab_path) {
  const std::filesystem::path ddf_path = temp_dir / L"deadlock_coach.ddf";
  out_cab_path = temp_dir / L"dlcoach.cab";

  {
    std::ofstream ddf(ddf_path, std::ios::binary | std::ios::trunc);
    if (!ddf) return false;
    ddf << ".OPTION EXPLICIT\r\n";
    ddf << ".Set CabinetNameTemplate=dlcoach.cab\r\n";
    ddf << ".Set DiskDirectoryTemplate=" << wide_to_utf8(temp_dir.wstring()) << "\r\n";
    ddf << ".Set Cabinet=on\r\n";
    ddf << ".Set Compress=on\r\n";
    ddf << ".Set CompressionType=MSZIP\r\n";
    ddf << ".Set MaxDiskSize=0\r\n";
    ddf << ".Set MaxCabinetSize=0\r\n";
    ddf << ".Set FolderSizeThreshold=0\r\n";
    ddf << ".Set InfFileName=NUL\r\n";
    ddf << ".Set RptFileName=NUL\r\n";
    for (const auto& f : files) {
      ddf << "\"" << wide_to_utf8(f.ddf_source) << "\" " << wide_to_utf8(f.file_id) << "\r\n";
    }
  }

  wchar_t sys_dir[MAX_PATH]{};
  GetSystemDirectoryW(sys_dir, MAX_PATH);
  const std::wstring makecab_exe = std::wstring(sys_dir) + L"\\makecab.exe";
  std::wstring cmd = L"\"" + makecab_exe + L"\" /F \"" + ddf_path.wstring() + L"\"";

  STARTUPINFOW si{};
  si.cb = sizeof(si);
  PROCESS_INFORMATION pi{};
  const std::wstring cwd_w = std::filesystem::absolute(working_dir).wstring();
  if (!CreateProcessW(makecab_exe.c_str(), cmd.data(), nullptr, nullptr, FALSE, CREATE_NO_WINDOW,
                      nullptr, cwd_w.c_str(), &si, &pi)) {
    std::wcerr << L"[make_msi] CreateProcessW(makecab.exe) failed: " << GetLastError() << L"\n";
    return false;
  }
  WaitForSingleObject(pi.hProcess, 300000);
  DWORD exit_code = 1;
  GetExitCodeProcess(pi.hProcess, &exit_code);
  CloseHandle(pi.hThread);
  CloseHandle(pi.hProcess);

  if (exit_code != 0 || !std::filesystem::exists(out_cab_path)) {
    std::wcerr << L"[make_msi] makecab.exe exited with code " << exit_code << L"\n";
    return false;
  }
  return true;
}

bool read_file_bytes(const std::filesystem::path& path, std::vector<uint8_t>& out) {
  std::ifstream in(path, std::ios::binary | std::ios::ate);
  if (!in) return false;
  const std::streamsize sz = in.tellg();
  if (sz < 0) return false;
  out.resize(static_cast<size_t>(sz));
  in.seekg(0, std::ios::beg);
  return sz == 0 || static_cast<bool>(in.read(reinterpret_cast<char*>(out.data()), sz));
}

bool set_summary_info(MSIHANDLE db, const std::wstring& package_code) {
  MsiHandleGuard sum;
  UINT rc = MsiGetSummaryInformationW(db, nullptr, 20, &sum.handle);
  if (rc != ERROR_SUCCESS) return false;

  FILETIME now_ft{};
  GetSystemTimeAsFileTime(&now_ft);

  auto set_i2 = [&](UINT pid, INT val) -> bool {
    return MsiSummaryInfoSetPropertyW(sum.handle, pid, VT_I2, val, nullptr, nullptr) ==
           ERROR_SUCCESS;
  };
  auto set_i4 = [&](UINT pid, INT val) -> bool {
    return MsiSummaryInfoSetPropertyW(sum.handle, pid, VT_I4, val, nullptr, nullptr) ==
           ERROR_SUCCESS;
  };
  auto set_str = [&](UINT pid, const wchar_t* s) -> bool {
    return MsiSummaryInfoSetPropertyW(sum.handle, pid, VT_LPSTR, 0, nullptr, s) == ERROR_SUCCESS;
  };
  auto set_ft = [&](UINT pid) -> bool {
    return MsiSummaryInfoSetPropertyW(sum.handle, pid, VT_FILETIME, 0, &now_ft, nullptr) ==
           ERROR_SUCCESS;
  };

  if (!set_i2(kPidCodepage, 1252) || !set_str(kPidTitle, L"Installation Database") ||
      !set_str(kPidSubject, L"Deadlock Coach") || !set_str(kPidAuthor, L"NessDan") ||
      !set_str(kPidKeywords, L"Installer, MSI, Deadlock, Coach, Overlay, ML") ||
      !set_str(kPidComments, L"100% local VAC-safe Deadlock Live Item Recommender & Overlay") ||
      !set_str(kPidTemplate, L"x64;1033") || !set_str(kPidRevNumber, package_code.c_str()) ||
      !set_ft(kPidCreateDtm) || !set_ft(kPidLastSaveDtm) || !set_i4(kPidPageCount, 500) ||
      !set_i4(kPidWordCount, 10) || !set_str(kPidAppName, L"Deadlock Coach MSI Builder") ||
      !set_i4(kPidSecurity, 2)) {
    return false;
  }

  return MsiSummaryInfoPersist(sum.handle) == ERROR_SUCCESS;
}

}  // namespace

int wmain(int argc, wchar_t* argv[]) {
  std::filesystem::path out_msi;
  std::wstring version = L"1.0.3";
  std::filesystem::path app_dir;
  std::filesystem::path exe_path;
  std::filesystem::path license_path;
  std::filesystem::path readme_path;
  std::filesystem::path icon_path;
  std::filesystem::path ca_dll_path;

  for (int i = 1; i < argc; ++i) {
    const std::wstring_view arg(argv[i]);
    auto next = [&]() -> const wchar_t* { return (i + 1 < argc) ? argv[++i] : nullptr; };
    if (arg == L"--out") {
      if (const wchar_t* v = next()) out_msi = v;
    } else if (arg == L"--version") {
      if (const wchar_t* v = next()) version = v;
    } else if (arg == L"--app-dir") {
      if (const wchar_t* v = next()) app_dir = v;
    } else if (arg == L"--exe") {
      if (const wchar_t* v = next()) exe_path = v;
    } else if (arg == L"--license") {
      if (const wchar_t* v = next()) license_path = v;
    } else if (arg == L"--readme") {
      if (const wchar_t* v = next()) readme_path = v;
    } else if (arg == L"--icon") {
      if (const wchar_t* v = next()) icon_path = v;
    } else if (arg == L"--ca-dll") {
      if (const wchar_t* v = next()) ca_dll_path = v;
    }
  }

  if (!app_dir.empty() && exe_path.empty()) {
    exe_path = app_dir / L"DeadlockCoach.exe";
  }

  if (out_msi.empty() || exe_path.empty() || license_path.empty() || readme_path.empty() ||
      icon_path.empty() || ca_dll_path.empty()) {
    std::wcerr << L"Usage: deadlock_make_msi --out <msi> --version <X.Y.Z> "
                  L"(--app-dir <dir> | --exe <exe>) --license <license> --readme <readme> "
                  L"--icon <ico> --ca-dll <dll>\n";
    return 1;
  }

  for (const auto& req : {exe_path, license_path, readme_path, icon_path, ca_dll_path}) {
    if (!std::filesystem::exists(req)) {
      std::wcerr << L"[make_msi] Missing input file: " << req.wstring() << L"\n";
      return 1;
    }
  }

  std::error_code ec;
  if (out_msi.has_parent_path()) {
    std::filesystem::create_directories(out_msi.parent_path(), ec);
  }
  const std::filesystem::path abs_out_msi = std::filesystem::absolute(out_msi);
  const std::filesystem::path abs_app_dir =
      app_dir.empty() ? std::filesystem::absolute(exe_path).parent_path()
                      : std::filesystem::absolute(app_dir);

  wchar_t temp_root[MAX_PATH]{};
  GetTempPathW(MAX_PATH, temp_root);
  const std::filesystem::path temp_dir =
      std::filesystem::path(temp_root) /
      (L"deadlock_coach_msi_" + std::to_wstring(GetCurrentProcessId()));
  std::filesystem::remove_all(temp_dir, ec);
  std::filesystem::create_directories(temp_dir, ec);

  auto cleanup_temp = [&]() {
    std::error_code rem_ec;
    std::filesystem::remove_all(temp_dir, rem_ec);
  };

  // Build deterministic directory & file manifest
  std::vector<DirEntry> dirs;
  std::map<std::wstring, size_t> dir_index_by_rel;
  std::vector<FileEntry> files;

  const std::wstring exe_version = version + L".0";
  {
    FileEntry fe;
    fe.file_id = L"DeadlockCoachExe";
    fe.comp_id = L"CompMain";
    fe.msi_filename = L"DLCOACH.EXE|DeadlockCoach.exe";
    fe.ddf_source = app_dir.empty() ? std::filesystem::absolute(exe_path).wstring()
                                    : L"DeadlockCoach.exe";
    fe.version = exe_version;
    fe.language = L"1033";
    fe.file_size = static_cast<uint32_t>(std::filesystem::file_size(exe_path));
    fe.sequence = 1;
    files.push_back(std::move(fe));
  }
  {
    FileEntry fe;
    fe.file_id = L"LicenseFile";
    fe.comp_id = L"CompMain";
    fe.msi_filename = L"LICENSE";
    fe.ddf_source = std::filesystem::absolute(license_path).wstring();
    fe.file_size = static_cast<uint32_t>(std::filesystem::file_size(license_path));
    fe.sequence = 2;
    files.push_back(std::move(fe));
  }
  {
    FileEntry fe;
    fe.file_id = L"ReadmeFile";
    fe.comp_id = L"CompMain";
    fe.msi_filename = L"README.MD|README.md";
    fe.ddf_source = std::filesystem::absolute(readme_path).wstring();
    fe.file_size = static_cast<uint32_t>(std::filesystem::file_size(readme_path));
    fe.sequence = 3;
    files.push_back(std::move(fe));
  }

  if (!app_dir.empty()) {
    std::vector<std::filesystem::path> rel_dirs;
    std::vector<std::filesystem::path> rel_files;
    for (const auto& entry : std::filesystem::recursive_directory_iterator(abs_app_dir)) {
      const auto rel = std::filesystem::relative(entry.path(), abs_app_dir);
      if (entry.is_directory()) {
        rel_dirs.push_back(rel);
      } else if (entry.is_regular_file()) {
        rel_files.push_back(rel);
      }
    }

    auto sort_by_depth_then_lex = [](const std::filesystem::path& a,
                                     const std::filesystem::path& b) {
      const std::wstring as = a.generic_wstring();
      const std::wstring bs = b.generic_wstring();
      const auto ad = std::count(as.begin(), as.end(), L'/');
      const auto bd = std::count(bs.begin(), bs.end(), L'/');
      if (ad != bd) return ad < bd;
      return as < bs;
    };
    std::sort(rel_dirs.begin(), rel_dirs.end(), sort_by_depth_then_lex);
    std::sort(rel_files.begin(), rel_files.end(),
              [](const std::filesystem::path& a, const std::filesystem::path& b) {
                return a.generic_wstring() < b.generic_wstring();
              });

    int dir_num = 0;
    for (const auto& rd : rel_dirs) {
      const std::wstring rel_key = rd.generic_wstring();
      if (rel_key.empty() || rel_key == L".") continue;
      ++dir_num;
      DirEntry de;
      de.rel_key = rel_key;
      de.dir_id = L"Dir_" + zero_pad(dir_num, 4);
      const auto parent_rel = rd.parent_path().generic_wstring();
      if (parent_rel.empty() || parent_rel == L".") {
        de.parent_id = L"INSTALLDIR";
      } else {
        auto it = dir_index_by_rel.find(parent_rel);
        if (it == dir_index_by_rel.end()) {
          std::wcerr << L"[make_msi] Missing parent directory for " << rel_key << L"\n";
          cleanup_temp();
          return 1;
        }
        de.parent_id = dirs[it->second].dir_id;
      }
      de.default_dir = L"D" + zero_pad(dir_num, 5) + L"|" + rd.filename().wstring();
      dir_index_by_rel[rel_key] = dirs.size();
      dirs.push_back(std::move(de));
    }

    int seq = 3;
    int comp_num = 0;
    for (const auto& rf : rel_files) {
      const std::wstring rel_generic = rf.generic_wstring();
      const std::wstring lower_rel = to_lower_copy(rel_generic);
      if (lower_rel == L"deadlockcoach.exe" || lower_rel == L"license" ||
          lower_rel == L"readme.md") {
        continue;
      }

      ++seq;
      const std::wstring file_id = L"F" + zero_pad(seq, 5);
      const std::wstring fname = rf.filename().wstring();
      const std::wstring parent_rel = rf.parent_path().generic_wstring();

      std::wstring comp_id = L"CompMain";
      if (!parent_rel.empty() && parent_rel != L".") {
        auto it = dir_index_by_rel.find(parent_rel);
        if (it == dir_index_by_rel.end()) {
          std::wcerr << L"[make_msi] Missing directory entry for file " << rel_generic << L"\n";
          cleanup_temp();
          return 1;
        }
        DirEntry& de = dirs[it->second];
        if (de.comp_id.empty()) {
          ++comp_num;
          de.comp_id = L"Comp_" + zero_pad(comp_num, 4);
          // Per-version Component GUIDs are safe and required with RemoveExistingProducts
          // sequenced after InstallInitialize (seq 1525), preventing InstallValidate from
          // disallowing upgrade components whose keyfiles carry PE version resources.
          de.comp_guid = make_deterministic_guid(
              "NessDan.DeadlockCoach.Comp:" + wide_to_utf8(version) + ":" +
                  wide_to_utf8(de.rel_key),
              nullptr, 0);
          de.key_path_file_id = file_id;
        }
        comp_id = de.comp_id;
      }

      const auto abs_file_path = abs_app_dir / rf;
      FileEntry fe;
      fe.file_id = file_id;
      fe.comp_id = comp_id;
      fe.msi_filename = L"F" + zero_pad(seq, 5) + make_short_ext(fname) + L"|" + fname;
      fe.ddf_source = rf.wstring();  // relative path inside abs_app_dir (keeps .ddf lines short!)
      fe.version = query_pe_file_version(abs_file_path);
      fe.file_size = static_cast<uint32_t>(std::filesystem::file_size(abs_file_path));
      fe.sequence = seq;
      files.push_back(std::move(fe));
    }
  }

  std::filesystem::path cab_path;
  if (!run_makecab(temp_dir, abs_app_dir, files, cab_path)) {
    cleanup_temp();
    return 1;
  }

  std::vector<uint8_t> cab_bytes;
  if (!read_file_bytes(cab_path, cab_bytes)) {
    cleanup_temp();
    return 1;
  }

  const std::wstring product_code = product_code_for_version(version);
  const std::wstring package_code = make_deterministic_guid(
      "NessDan.DeadlockCoach.Package:" + wide_to_utf8(version), cab_bytes.data(), cab_bytes.size());

  DeleteFileW(abs_out_msi.c_str());

  MsiHandleGuard db;
  UINT rc = MsiOpenDatabaseW(abs_out_msi.c_str(), MSIDBOPEN_CREATEDIRECT, &db.handle);
  if (rc != ERROR_SUCCESS) {
    std::wcerr << L"[make_msi] MsiOpenDatabaseW failed: " << rc << L"\n";
    cleanup_temp();
    return 1;
  }

  const bool schema_ok =
      exec_sql(db.handle,
               L"CREATE TABLE `Property` (`Property` CHAR(72) NOT NULL, `Value` LONGCHAR NOT NULL "
               L"PRIMARY KEY `Property`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `Directory` (`Directory` CHAR(72) NOT NULL, `Directory_Parent` "
               L"CHAR(72), `DefaultDir` CHAR(255) NOT NULL LOCALIZABLE PRIMARY KEY `Directory`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `Component` (`Component` CHAR(72) NOT NULL, `ComponentId` CHAR(38), "
               L"`Directory_` CHAR(72) NOT NULL, `Attributes` SHORT NOT NULL, `Condition` "
               L"CHAR(255), `KeyPath` CHAR(72) PRIMARY KEY `Component`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `Feature` (`Feature` CHAR(38) NOT NULL, `Feature_Parent` CHAR(38), "
               L"`Title` CHAR(64) LOCALIZABLE, `Description` CHAR(255) LOCALIZABLE, `Display` "
               L"SHORT, `Level` SHORT NOT NULL, `Directory_` CHAR(72), `Attributes` SHORT NOT NULL "
               L"PRIMARY KEY `Feature`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `FeatureComponents` (`Feature_` CHAR(38) NOT NULL, `Component_` "
               L"CHAR(72) NOT NULL PRIMARY KEY `Feature_`, `Component_`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `File` (`File` CHAR(72) NOT NULL, `Component_` CHAR(72) NOT NULL, "
               L"`FileName` CHAR(255) NOT NULL LOCALIZABLE, `FileSize` LONG NOT NULL, `Version` "
               L"CHAR(72), `Language` CHAR(20), `Attributes` SHORT, `Sequence` LONG NOT NULL "
               L"PRIMARY KEY `File`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `Media` (`DiskId` SHORT NOT NULL, `LastSequence` LONG NOT NULL, "
               L"`DiskPrompt` CHAR(64) LOCALIZABLE, `Cabinet` CHAR(255), `VolumeLabel` CHAR(32), "
               L"`Source` CHAR(72) PRIMARY KEY `DiskId`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `Icon` (`Name` CHAR(72) NOT NULL, `Data` OBJECT NOT NULL PRIMARY KEY "
               L"`Name`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `Shortcut` (`Shortcut` CHAR(72) NOT NULL, `Directory_` CHAR(72) NOT "
               L"NULL, `Name` CHAR(128) NOT NULL LOCALIZABLE, `Component_` CHAR(72) NOT NULL, "
               L"`Target` CHAR(72) NOT NULL, `Arguments` CHAR(255), `Description` CHAR(255) "
               L"LOCALIZABLE, `Hotkey` SHORT, `Icon_` CHAR(72), `IconIndex` SHORT, `ShowCmd` "
               L"SHORT, `WkDir` CHAR(72) PRIMARY KEY `Shortcut`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `Registry` (`Registry` CHAR(72) NOT NULL, `Root` SHORT NOT NULL, "
               L"`Key` CHAR(255) NOT NULL LOCALIZABLE, `Name` CHAR(255) LOCALIZABLE, `Value` "
               L"LONGCHAR LOCALIZABLE, `Component_` CHAR(72) NOT NULL PRIMARY KEY `Registry`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `Environment` (`Environment` CHAR(72) NOT NULL, `Name` CHAR(255) NOT "
               L"NULL LOCALIZABLE, `Value` CHAR(255) LOCALIZABLE, `Component_` CHAR(72) NOT NULL "
               L"PRIMARY KEY `Environment`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `RemoveFile` (`FileKey` CHAR(72) NOT NULL, `Component_` CHAR(72) NOT "
               L"NULL, `FileName` CHAR(255) LOCALIZABLE, `DirProperty` CHAR(72) NOT NULL, "
               L"`InstallMode` SHORT NOT NULL PRIMARY KEY `FileKey`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `Upgrade` (`UpgradeCode` CHAR(38) NOT NULL, `VersionMin` CHAR(20), "
               L"`VersionMax` CHAR(20), `Language` CHAR(255), `Attributes` LONG NOT NULL, `Remove` "
               L"CHAR(255), `ActionProperty` CHAR(72) NOT NULL PRIMARY KEY `UpgradeCode`, "
               L"`VersionMin`, `VersionMax`, `Language`, `Attributes`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `LaunchCondition` (`Condition` CHAR(255) NOT NULL, `Description` "
               L"CHAR(255) NOT NULL LOCALIZABLE PRIMARY KEY `Condition`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `Binary` (`Name` CHAR(72) NOT NULL, `Data` OBJECT NOT NULL PRIMARY "
               L"KEY `Name`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `CustomAction` (`Action` CHAR(72) NOT NULL, `Type` SHORT NOT NULL, "
               L"`Source` CHAR(72), `Target` CHAR(255) PRIMARY KEY `Action`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `InstallExecuteSequence` (`Action` CHAR(72) NOT NULL, `Condition` "
               L"CHAR(255), `Sequence` SHORT PRIMARY KEY `Action`)") &&
      exec_sql(db.handle,
               L"CREATE TABLE `InstallUISequence` (`Action` CHAR(72) NOT NULL, `Condition` "
               L"CHAR(255), `Sequence` SHORT PRIMARY KEY `Action`)");

  if (!schema_ok) {
    cleanup_temp();
    return 1;
  }

  const bool props_ok =
      insert_property(db.handle, L"ProductCode", product_code) &&
      insert_property(db.handle, L"ProductName", L"Deadlock Coach") &&
      insert_property(db.handle, L"ProductVersion", version) &&
      insert_property(db.handle, L"ProductLanguage", L"1033") &&
      insert_property(db.handle, L"Manufacturer", L"NessDan") &&
      insert_property(db.handle, L"UpgradeCode", kUpgradeCode) &&
      insert_property(db.handle, L"LIMITUI", L"1") &&
      insert_property(db.handle, L"ARPNOMODIFY", L"1") &&
      insert_property(db.handle, L"ARPNOREPAIR", L"1") &&
      insert_property(db.handle, L"ARPPRODUCTICON", L"DeadlockCoachIcon.ico") &&
      insert_property(
          db.handle, L"ARPCOMMENTS",
          L"100% local, VAC-safe Deadlock Live Item Recommender & Shop Guide") &&
      insert_property(db.handle, L"MSIFASTINSTALL", L"7") &&
      insert_property(db.handle, L"MSIRESTARTMANAGERCONTROL", L"Disable") &&
      insert_property(db.handle, L"SecureCustomProperties",
                      L"OLDPRODUCTS;NEWERPRODUCTFOUND;UPGRADINGPRODUCTCODE");

  if (!props_ok) {
    cleanup_temp();
    return 1;
  }

  const std::wstring comp_main_guid =
      (version == L"1.0.0")
          ? std::wstring(kCompMainGuid)
          : make_deterministic_guid("NessDan.DeadlockCoach.CompMain:" + wide_to_utf8(version),
                                    nullptr, 0);
  const std::wstring comp_shortcut_guid =
      (version == L"1.0.0")
          ? std::wstring(kCompShortcutGuid)
          : make_deterministic_guid("NessDan.DeadlockCoach.CompShortcut:" + wide_to_utf8(version),
                                    nullptr, 0);

  const std::wstring comp_main_sql =
      std::wstring(
          L"INSERT INTO `Component` (`Component`, `ComponentId`, `Directory_`, `Attributes`, "
          L"`Condition`, `KeyPath`) VALUES ('CompMain', '") +
      comp_main_guid + L"', 'INSTALLDIR', 256, '', 'DeadlockCoachExe')";
  const std::wstring comp_shortcut_sql =
      std::wstring(
          L"INSERT INTO `Component` (`Component`, `ComponentId`, `Directory_`, `Attributes`, "
          L"`Condition`, `KeyPath`) VALUES ('CompShortcut', '") +
      comp_shortcut_guid + L"', 'ProgramMenuFolder', 260, '', 'RegInstallMarker')";

  const std::wstring media_sql =
      L"INSERT INTO `Media` (`DiskId`, `LastSequence`, `DiskPrompt`, `Cabinet`, "
      L"`VolumeLabel`, `Source`) VALUES (1, " +
      std::to_wstring(files.size()) + L", '', '#dlcoach.cab', '', '')";

  const std::wstring upgrade_old_sql =
      std::wstring(
          L"INSERT INTO `Upgrade` (`UpgradeCode`, `VersionMin`, `VersionMax`, `Language`, "
          L"`Attributes`, `Remove`, `ActionProperty`) VALUES ('") +
      kUpgradeCode + L"', '0.0.0', '" + version + L"', '', 256, '', 'OLDPRODUCTS')";
  const std::wstring upgrade_new_sql =
      std::wstring(
          L"INSERT INTO `Upgrade` (`UpgradeCode`, `VersionMin`, `VersionMax`, `Language`, "
          L"`Attributes`, `Remove`, `ActionProperty`) VALUES ('") +
      kUpgradeCode + L"', '" + version + L"', '', '', 2, '', 'NEWERPRODUCTFOUND')";

  const bool base_rows_ok =
      exec_sql(db.handle,
               L"INSERT INTO `Directory` (`Directory`, `Directory_Parent`, `DefaultDir`) VALUES "
               L"('TARGETDIR', '', 'SourceDir')") &&
      exec_sql(db.handle,
               L"INSERT INTO `Directory` (`Directory`, `Directory_Parent`, `DefaultDir`) VALUES "
               L"('LocalAppDataFolder', 'TARGETDIR', '.')") &&
      exec_sql(db.handle,
               L"INSERT INTO `Directory` (`Directory`, `Directory_Parent`, `DefaultDir`) VALUES "
               L"('ProgramsFolderUser', 'LocalAppDataFolder', 'PROGRAMS|Programs')") &&
      exec_sql(db.handle,
               L"INSERT INTO `Directory` (`Directory`, `Directory_Parent`, `DefaultDir`) VALUES "
               L"('INSTALLDIR', 'ProgramsFolderUser', 'DLCOACH|DeadlockCoach')") &&
      exec_sql(db.handle,
               L"INSERT INTO `Directory` (`Directory`, `Directory_Parent`, `DefaultDir`) VALUES "
               L"('ProgramMenuFolder', 'TARGETDIR', '.')") &&
      exec_sql(db.handle, comp_main_sql.c_str()) &&
      exec_sql(db.handle, comp_shortcut_sql.c_str()) &&
      exec_sql(db.handle,
               L"INSERT INTO `Feature` (`Feature`, `Feature_Parent`, `Title`, `Description`, "
               L"`Display`, `Level`, `Directory_` , `Attributes`) VALUES ('MainFeature', '', "
               L"'Deadlock Coach', 'Deadlock Live Item Recommender & Shop Overlay', 1, 1, "
               L"'INSTALLDIR', 0)") &&
      exec_sql(db.handle,
               L"INSERT INTO `FeatureComponents` (`Feature_`, `Component_`) VALUES ('MainFeature', "
               L"'CompMain')") &&
      exec_sql(db.handle,
               L"INSERT INTO `FeatureComponents` (`Feature_`, `Component_`) VALUES ('MainFeature', "
               L"'CompShortcut')") &&
      exec_sql(db.handle, media_sql.c_str()) &&
      exec_sql(
          db.handle,
          L"INSERT INTO `Shortcut` (`Shortcut`, `Directory_`, `Name`, `Component_`, `Target`, "
          L"`Arguments`, `Description`, `Hotkey`, `Icon_`, `IconIndex`, `ShowCmd`, `WkDir`) VALUES "
          L"('StartMenuShortcut', 'ProgramMenuFolder', 'DLCOACH|Deadlock Coach', 'CompShortcut', "
          L"'[#DeadlockCoachExe]', '', '100% local Deadlock Live Item Recommender & Shop Guide', "
          L"0, 'DeadlockCoachIcon.ico', 0, 1, 'INSTALLDIR')") &&
      exec_sql(db.handle,
               L"INSERT INTO `Registry` (`Registry`, `Root`, `Key`, `Name`, `Value`, `Component_`) "
               L"VALUES ('RegInstallMarker', 1, 'Software\\NessDan\\DeadlockCoach', 'Version', "
               L"'[ProductVersion]', 'CompShortcut')") &&
      exec_sql(db.handle,
               L"INSERT INTO `Environment` (`Environment`, `Name`, `Value`, `Component_`) VALUES "
               L"('EnvUserPath', '=-Path', '[~];[INSTALLDIR]', 'CompMain')") &&
      exec_sql(db.handle,
               L"INSERT INTO `RemoveFile` (`FileKey`, `Component_`, `FileName`, `DirProperty`, "
               L"`InstallMode`) VALUES ('CleanInstallDir', 'CompShortcut', '', 'INSTALLDIR', 2)") &&
      exec_sql(db.handle, upgrade_old_sql.c_str()) &&
      exec_sql(db.handle, upgrade_new_sql.c_str()) &&
      exec_sql(db.handle,
               L"INSERT INTO `LaunchCondition` (`Condition`, `Description`) VALUES ('VersionNT64', "
               L"'Deadlock Coach requires 64-bit Windows 10 or Windows 11.')") &&
      exec_sql(db.handle,
               L"INSERT INTO `LaunchCondition` (`Condition`, `Description`) VALUES ('NOT "
               L"NEWERPRODUCTFOUND', 'A newer version of Deadlock Coach is already installed.')") &&
      exec_sql(db.handle,
               L"INSERT INTO `CustomAction` (`Action`, `Type`, `Source`, `Target`) VALUES "
               L"('QuitRunningDeadlockCoach', 65, 'DeadlockCoachCaDll', 'QuitDeadlockCoach')") &&
      exec_sql(db.handle,
               L"INSERT INTO `CustomAction` (`Action`, `Type`, `Source`, `Target`) VALUES "
               L"('CleanupStartupRegistry', 65, 'DeadlockCoachCaDll', 'CleanupStartupRunKey')");

  if (!base_rows_ok) {
    cleanup_temp();
    return 1;
  }

  // Parameterized batch inserts for dynamic --onedir Directory, Component, FeatureComponents, File, RemoveFile
  {
    MsiHandleGuard dir_view, comp_view, fc_view, rf_view, file_view;
    if (MsiDatabaseOpenViewW(
            db.handle, L"SELECT `Directory`, `Directory_Parent`, `DefaultDir` FROM `Directory`",
            &dir_view.handle) != ERROR_SUCCESS ||
        MsiViewExecute(dir_view.handle, 0) != ERROR_SUCCESS ||
        MsiDatabaseOpenViewW(
            db.handle,
            L"SELECT `Component`, `ComponentId`, `Directory_`, `Attributes`, `Condition`, "
            L"`KeyPath` FROM `Component`",
            &comp_view.handle) != ERROR_SUCCESS ||
        MsiViewExecute(comp_view.handle, 0) != ERROR_SUCCESS ||
        MsiDatabaseOpenViewW(
            db.handle, L"SELECT `Feature_`, `Component_` FROM `FeatureComponents`",
            &fc_view.handle) != ERROR_SUCCESS ||
        MsiViewExecute(fc_view.handle, 0) != ERROR_SUCCESS ||
        MsiDatabaseOpenViewW(
            db.handle,
            L"SELECT `FileKey`, `Component_`, `FileName`, `DirProperty`, `InstallMode` FROM "
            L"`RemoveFile`",
            &rf_view.handle) != ERROR_SUCCESS ||
        MsiViewExecute(rf_view.handle, 0) != ERROR_SUCCESS ||
        MsiDatabaseOpenViewW(
            db.handle,
            L"SELECT `File`, `Component_`, `FileName`, `FileSize`, `Version`, `Language`, "
            L"`Attributes`, `Sequence` FROM `File`",
            &file_view.handle) != ERROR_SUCCESS ||
        MsiViewExecute(file_view.handle, 0) != ERROR_SUCCESS) {
      std::wcerr << L"[make_msi] Failed opening batch insert views.\n";
      cleanup_temp();
      return 1;
    }

    int rf_idx = 0;
    for (const auto& de : dirs) {
      {
        MsiHandleGuard rec(MsiCreateRecord(3));
        MsiRecordSetStringW(rec.handle, 1, de.dir_id.c_str());
        MsiRecordSetStringW(rec.handle, 2, de.parent_id.c_str());
        MsiRecordSetStringW(rec.handle, 3, de.default_dir.c_str());
        if (MsiViewModify(dir_view.handle, MSIMODIFY_INSERT, rec.handle) != ERROR_SUCCESS) {
          std::wcerr << L"[make_msi] Failed inserting Directory " << de.dir_id << L"\n";
          cleanup_temp();
          return 1;
        }
      }
      if (!de.comp_id.empty()) {
        MsiHandleGuard rec(MsiCreateRecord(6));
        MsiRecordSetStringW(rec.handle, 1, de.comp_id.c_str());
        MsiRecordSetStringW(rec.handle, 2, de.comp_guid.c_str());
        MsiRecordSetStringW(rec.handle, 3, de.dir_id.c_str());
        MsiRecordSetInteger(rec.handle, 4, 256);  // msidbComponentAttributes64bit
        MsiRecordSetStringW(rec.handle, 5, L"");
        MsiRecordSetStringW(rec.handle, 6, de.key_path_file_id.c_str());
        if (MsiViewModify(comp_view.handle, MSIMODIFY_INSERT, rec.handle) != ERROR_SUCCESS) {
          std::wcerr << L"[make_msi] Failed inserting Component " << de.comp_id << L"\n";
          cleanup_temp();
          return 1;
        }

        MsiHandleGuard fc_rec(MsiCreateRecord(2));
        MsiRecordSetStringW(fc_rec.handle, 1, L"MainFeature");
        MsiRecordSetStringW(fc_rec.handle, 2, de.comp_id.c_str());
        if (MsiViewModify(fc_view.handle, MSIMODIFY_INSERT, fc_rec.handle) != ERROR_SUCCESS) {
          std::wcerr << L"[make_msi] Failed inserting FeatureComponents " << de.comp_id << L"\n";
          cleanup_temp();
          return 1;
        }
      }
      {
        ++rf_idx;
        const std::wstring rf_key = L"CleanDir_" + zero_pad(rf_idx, 4);
        MsiHandleGuard rf_rec(MsiCreateRecord(5));
        MsiRecordSetStringW(rf_rec.handle, 1, rf_key.c_str());
        MsiRecordSetStringW(rf_rec.handle, 2, L"CompShortcut");
        MsiRecordSetStringW(rf_rec.handle, 3, L"");
        MsiRecordSetStringW(rf_rec.handle, 4, de.dir_id.c_str());
        MsiRecordSetInteger(rf_rec.handle, 5, 2);  // remove on uninstall
        if (MsiViewModify(rf_view.handle, MSIMODIFY_INSERT, rf_rec.handle) != ERROR_SUCCESS) {
          std::wcerr << L"[make_msi] Failed inserting RemoveFile " << rf_key << L"\n";
          cleanup_temp();
          return 1;
        }
      }
    }

    for (const auto& fe : files) {
      MsiHandleGuard rec(MsiCreateRecord(8));
      MsiRecordSetStringW(rec.handle, 1, fe.file_id.c_str());
      MsiRecordSetStringW(rec.handle, 2, fe.comp_id.c_str());
      MsiRecordSetStringW(rec.handle, 3, fe.msi_filename.c_str());
      MsiRecordSetInteger(rec.handle, 4, static_cast<int>(fe.file_size));
      if (!fe.version.empty()) {
        MsiRecordSetStringW(rec.handle, 5, fe.version.c_str());
      }
      if (!fe.language.empty()) {
        MsiRecordSetStringW(rec.handle, 6, fe.language.c_str());
      }
      MsiRecordSetInteger(rec.handle, 7, 16384);  // msidbFileAttributesCompressed
      MsiRecordSetInteger(rec.handle, 8, fe.sequence);
      if (MsiViewModify(file_view.handle, MSIMODIFY_INSERT, rec.handle) != ERROR_SUCCESS) {
        std::wcerr << L"[make_msi] Failed inserting File " << fe.file_id << L" ("
                   << fe.msi_filename << L")\n";
        cleanup_temp();
        return 1;
      }
    }
  }

  const bool streams_ok =
      insert_stream_row(db.handle, L"SELECT `Name`, `Data` FROM `_Streams`", L"dlcoach.cab",
                        cab_path) &&
      insert_stream_row(db.handle, L"SELECT `Name`, `Data` FROM `Icon`", L"DeadlockCoachIcon.ico",
                        icon_path) &&
      insert_stream_row(db.handle, L"SELECT `Name`, `Data` FROM `Binary`", L"DeadlockCoachCaDll",
                        ca_dll_path);

  if (!streams_ok) {
    cleanup_temp();
    return 1;
  }

  const bool seq_ok =
      insert_sequence(db.handle, L"InstallExecuteSequence", L"LaunchConditions", nullptr, 100) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"FindRelatedProducts", nullptr, 200) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"ValidateProductID", nullptr, 700) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"CostInitialize", nullptr, 800) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"FileCost", nullptr, 900) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"CostFinalize", nullptr, 1000) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"MigrateFeatureStates", nullptr,
                      1200) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"QuitRunningDeadlockCoach", nullptr,
                      1350) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"CleanupStartupRegistry",
                      L"(REMOVE=\"ALL\") AND (NOT UPGRADINGPRODUCTCODE)", 1360) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"InstallValidate", nullptr, 1400) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"InstallInitialize", nullptr, 1500) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"RemoveExistingProducts", nullptr,
                      1525) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"ProcessComponents", nullptr, 1600) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"UnpublishFeatures", nullptr, 1800) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"RemoveRegistryValues", nullptr,
                      2600) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"RemoveShortcuts", nullptr, 3200) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"RemoveEnvironmentStrings", nullptr,
                      3300) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"RemoveFiles", nullptr, 3500) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"RemoveFolders", nullptr, 3600) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"CreateFolders", nullptr, 3700) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"InstallFiles", nullptr, 4000) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"CreateShortcuts", nullptr, 4500) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"WriteRegistryValues", nullptr,
                      5000) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"WriteEnvironmentStrings", nullptr,
                      5200) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"RegisterUser", nullptr, 6000) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"RegisterProduct", nullptr, 6100) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"PublishFeatures", nullptr, 6300) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"PublishProduct", nullptr, 6400) &&
      insert_sequence(db.handle, L"InstallExecuteSequence", L"InstallFinalize", nullptr, 6600) &&
      insert_sequence(db.handle, L"InstallUISequence", L"LaunchConditions", nullptr, 100) &&
      insert_sequence(db.handle, L"InstallUISequence", L"FindRelatedProducts", nullptr, 200) &&
      insert_sequence(db.handle, L"InstallUISequence", L"CostInitialize", nullptr, 800) &&
      insert_sequence(db.handle, L"InstallUISequence", L"FileCost", nullptr, 900) &&
      insert_sequence(db.handle, L"InstallUISequence", L"CostFinalize", nullptr, 1000) &&
      insert_sequence(db.handle, L"InstallUISequence", L"MigrateFeatureStates", nullptr, 1200) &&
      insert_sequence(db.handle, L"InstallUISequence", L"ExecuteAction", nullptr, 1300);

  if (!seq_ok || !set_summary_info(db.handle, package_code)) {
    cleanup_temp();
    return 1;
  }

  rc = MsiDatabaseCommit(db.handle);
  if (rc != ERROR_SUCCESS) {
    std::wcerr << L"[make_msi] MsiDatabaseCommit failed: " << rc << L"\n";
    cleanup_temp();
    return 1;
  }

  MsiCloseHandle(db.handle);
  db.handle = 0;
  cleanup_temp();

  std::wcout << L"Built MSI: " << abs_out_msi.wstring() << L"\n";
  std::wcout << L"Files packed: " << files.size() << L" across " << (dirs.size() + 1)
             << L" directories\n";
  std::wcout << L"ProductCode: " << product_code << L"\n";
  std::wcout << L"UpgradeCode: " << kUpgradeCode << L"\n";
  std::wcout << L"PackageCode: " << package_code << L"\n";
  return 0;
}
