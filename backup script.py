import os
import subprocess
import json
from datetime import datetime
import sys
from colorama import Fore, Style, init

# Initialize colorama for colored console output and support Unicode
init(autoreset=True)

# Ensure console output handles Unicode
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

# ----------------------
# Helpers for config keys
# ----------------------
def cfg_get(cfg, *keys, default=None):
    for k in keys:
        if k in cfg:
            return cfg[k]
    return default

def normpath_for_os(p):
    """Normalize path for the current OS and expand env/user vars."""
    if p is None:
        return None
    p = str(p).replace('/', os.path.sep).replace('\\', os.path.sep)
    p = os.path.expandvars(os.path.expanduser(p))
    return os.path.normpath(p)

def to_forward_slashes(p):
    if p is None:
        return None
    return str(p).replace('\\', '/')

def basename_from_path(p):
    p = normpath_for_os(p)
    base = os.path.basename(p)
    if base:
        return base
    drive = os.path.splitdrive(p)[0].replace(':', '')
    return drive or p.replace(os.path.sep, '_')

# ----------------------
# Load config (utf-8)
# ----------------------
with open('config.json', 'r', encoding='utf-8') as f:
    raw_cfg = json.load(f)

backup_root = cfg_get(raw_cfg, 'backup_root', 'backup_source', 'backup_dest')
archive_dest = cfg_get(raw_cfg, 'archive_dest', 'zip_dest', 'zip_destination')
symlink_entries = cfg_get(raw_cfg, 'symlinks', 'links', 'symlink_entries', [])
groups = cfg_get(raw_cfg, 'groups', 'archives', 'backup_groups', [])
# TOP-LEVEL exclusions only (no group-specific exclusions)
exclusions = cfg_get(raw_cfg, 'exclusions', 'exclude', 'excluded', [])

# Normalize root paths
backup_root = normpath_for_os(backup_root)
archive_dest = normpath_for_os(archive_dest)

# Ensure backup and archive directories exist
os.makedirs(backup_root, exist_ok=True)
os.makedirs(archive_dest, exist_ok=True)

# ----------------------
# Path utility functions
# ----------------------
def is_subpath(path, parent):
    """Return True if path is inside parent (same drive)."""
    try:
        path_abs = os.path.abspath(path)
        parent_abs = os.path.abspath(parent)
        return os.path.commonpath([path_abs, parent_abs]) == parent_abs
    except ValueError:
        # Different drives
        return False

def normalize_to_abs(ex):
    """Convert exclusion entry to an absolute path if it looks like a path.
    If it is relative (no drive and not starting with /), treat relative to backup_root."""
    if not ex or not str(ex).strip():
        return None
    ex = str(ex).strip()
    ex_expanded = os.path.expanduser(os.path.expandvars(ex))
    if os.path.isabs(ex_expanded) or (':' in ex_expanded and len(ex_expanded) > 1 and ex_expanded[1] == ':'):
        return os.path.normpath(ex_expanded)
    return os.path.normpath(os.path.join(backup_root, ex_expanded))

def make_7z_exclude_args_for_folder(folder_path, exclusions_list):
    """Generate -x! excludes for 7z for the folder_path using global exclusions.

    Optimized: does a *single* walk for basename-type exclusions.
    """
    folder_abs = os.path.abspath(folder_path)
    exclude_args = []
    seen = set()

    # split exclusions into path-like and basename-like
    path_like = []
    basename_set = set()
    for raw in exclusions_list:
        if not raw or not str(raw).strip():
            continue
        raw = str(raw).strip()
        if ('/' not in raw) and ('\\' not in raw) and (':' not in raw):
            basename_set.add(raw.lower())
        else:
            abs_path = normalize_to_abs(raw)
            if abs_path:
                path_like.append(abs_path)

    # explicit path-like exclusions
    for ex_abs in path_like:
        if is_subpath(ex_abs, folder_abs):
            pat = to_forward_slashes(ex_abs)
            c1 = f"-x!{pat}/*"
            c2 = f"-x!{pat}"
            if c1 not in seen:
                exclude_args.append(c1); seen.add(c1)
            if c2 not in seen:
                exclude_args.append(c2); seen.add(c2)

    # basename exclusions (single walk)
    if basename_set:
        for root, dirs, files in os.walk(folder_abs, topdown=True):
            for d in list(dirs):
                if d.lower() in basename_set:
                    ex_abs = os.path.join(root, d)
                    pat = to_forward_slashes(ex_abs)
                    c1 = f"-x!{pat}/*"
                    c2 = f"-x!{pat}"
                    if c1 not in seen:
                        exclude_args.append(c1); seen.add(c1)
                    if c2 not in seen:
                        exclude_args.append(c2); seen.add(c2)
                    dirs.remove(d)
            for f in files:
                if f.lower() in basename_set:
                    ex_abs = os.path.join(root, f)
                    pat = to_forward_slashes(ex_abs)
                    c = f"-x!{pat}"
                    if c not in seen:
                        exclude_args.append(c); seen.add(c)

    return exclude_args

def _preserved_target_for_source(source):
    """
    Build an inferred target path under backup_root that preserves the drive letter
    as a top-level folder and the entire source path after the drive.

    Examples:
      source = "G:/Emulation/.../config"
      returns os.path.join(backup_root, "G", "Emulation", "...", "config")
    """
    src = normpath_for_os(source)
    drive, rest = os.path.splitdrive(src)  # drive -> 'G:' , rest -> '/Emulation/...'
    # sanitize drive -> 'G'
    drive_label = drive.replace(':', '').replace('\\', '').replace('/', '')
    # strip leading separators from rest
    rest = rest.lstrip(os.path.sep).lstrip('/')
    if drive_label:
        target_rel = os.path.join(drive_label, rest) if rest else drive_label
    else:
        # no drive found (maybe a UNC or relative) — fallback to the original basename path
        target_rel = rest or os.path.basename(src)
    target_full = normpath_for_os(os.path.join(backup_root, target_rel))
    return target_full

# ----------------------
# Symlink creation
# ----------------------
def create_symlink(source_raw, targets_list=None):
    """
    Create symlink(s) for source_raw.
    - If targets_list is provided: same behavior as before (absolute targets used as-is,
      relative targets placed under backup_root).
    - If targets_list is None: infer full preserved path under backup_root using
      _preserved_target_for_source(source_raw).
    """
    source = normpath_for_os(source_raw)
    if not source or not os.path.exists(source):
        print(Fore.RED + f"Source does not exist: {source}")
        return

    # Determine targets to create
    if targets_list is None:
        # create preserved full path target
        targets = [_preserved_target_for_source(source)]
        print(Fore.YELLOW + f"No symlink targets provided for '{source_raw}', auto-using preserved path under backup root: '{targets[0]}'")
    else:
        # ensure list
        if isinstance(targets_list, list):
            targets = targets_list
        else:
            targets = [targets_list]

    for target in targets:
        # if explicit absolute target provided -> use as-is (normalize)
        if os.path.isabs(str(target)):
            full_target_path = normpath_for_os(target)
        else:
            # relative target -> interpret under backup_root (backwards-compatible)
            full_target_path = normpath_for_os(os.path.join(backup_root, target))

        target_dir = os.path.dirname(full_target_path)
        # ensure parent directories exist
        if not os.path.exists(target_dir):
            try:
                os.makedirs(target_dir, exist_ok=True)
                # slight info for large trees
                print(Fore.CYAN + f"Created parent dirs for symlink target: {target_dir}")
            except OSError as e:
                print(Fore.RED + f"Failed to create parent directories for {full_target_path}: {e}")
                continue

        # if target already exists -> warn and skip (avoid clobber)
        if os.path.exists(full_target_path) or os.path.islink(full_target_path):
            print(Fore.RED + f"Cannot create symlink, target already exists: {full_target_path}")
            continue

        # create symlink (directory vs file)
        try:
            if os.path.isdir(source):
                os.symlink(source, full_target_path, target_is_directory=True)
            else:
                # file symlink
                os.symlink(source, full_target_path)
            print(Fore.GREEN + f"Created symlink: {source} -> {full_target_path}")
        except OSError as e:
            print(Fore.RED + f"Failed to create symlink for: {source} -> {full_target_path}")
            print(f"Error: {e}")

# ----------------------
# Zip creation supporting multiple sources per group (global exclusions only)
# ----------------------
def create_zip(sources, zip_name):
    """
    sources: list of source paths relative to backup_root (e.g. ['D/Program Files','D/Users'])
    zip_name: output name (no extension)
    """
    # normalize incoming sources to list of relative paths under backup_root
    src_list_rel = []
    for s in sources:
        if not s or not str(s).strip():
            continue
        s_rel = str(s).strip()
        s_abs = normpath_for_os(os.path.join(backup_root, s_rel))
        if os.path.exists(s_abs):
            src_list_rel.append(s_rel)
        else:
            print(Fore.RED + f"Warning: source does not exist or is inaccessible, skipping: {s_abs}")

    if not src_list_rel:
        print(Fore.RED + f"No valid sources for zip '{zip_name}'. Skipping.")
        return

    # compute union of exclude args for each source (global exclusions only)
    exclude_args = []
    seen = set()
    for rel_path in src_list_rel:
        path = normpath_for_os(os.path.join(backup_root, rel_path))
        args = make_7z_exclude_args_for_folder(path, exclusions)
        for a in args:
            if a not in seen:
                exclude_args.append(a)
                seen.add(a)

    # prepare zip path
    current_date = datetime.now().strftime("%d-%m-%Y")
    safe_zipname = f"{current_date} {zip_name}.7z"
    zip_path = normpath_for_os(os.path.join(archive_dest, safe_zipname))

    # display what will be archived
    print(Fore.CYAN + f"Creating archive: {safe_zipname}")
    print(Fore.CYAN + "Sources:")
    for p in src_list_rel:
        print(Fore.CYAN + f"  {p}")
    if exclude_args:
        print(Fore.YELLOW + f"Applying {len(exclude_args)} global exclusion pattern(s):")
        for ex in exclude_args:
            print(Fore.YELLOW + f"  {ex}")

    # build and run 7z command (multiple input paths allowed)
    script_dir = os.path.dirname(os.path.abspath(__file__))
    exclude_file = os.path.join(script_dir, "exclusions.txt")
    original_cwd = os.getcwd()
    try:
        os.chdir(backup_root)
        cmd = ['7z', 'a', '-wG:\\TEMP', zip_path] + src_list_rel + [f'-xr@{exclude_file}']
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
        print(Fore.GREEN + f"Compressed into: {zip_path}")
    except subprocess.CalledProcessError as e:
        print(Fore.RED + f"7z failed for {zip_name}: return {e.returncode}")
        stderr = e.stderr.decode('utf-8', errors='ignore') if e.stderr else ''
        if stderr:
            print(Fore.RED + stderr)
    finally:
        os.chdir(original_cwd)

# ----------------------
# Interactive loop
# ----------------------
def run_backup_app():
    while True:
        print(Fore.BLUE + "\nPlease choose an action:" + Style.RESET_ALL)
        print(Fore.BLUE + "1. Create symlinks" + Style.RESET_ALL)
        print(Fore.BLUE + "2. Zip files" + Style.RESET_ALL)
        print(Fore.BLUE + "3. Restore files (Not implemented yet)" + Style.RESET_ALL)
        print(Fore.BLUE + "4. Exit" + Style.RESET_ALL)

        choice = input(Fore.BLUE + "Enter your choice (1-4): " + Style.RESET_ALL).strip()

        if choice == '1':
            for entry in symlink_entries:
                if isinstance(entry, dict):
                    source = entry.get('source') or entry.get('path') or entry.get('src')
                    targets = entry.get('targets') or entry.get('target')
                else:
                    source = entry
                    targets = None
                create_symlink(source, targets)

        elif choice == '2':
            for group in groups:
                # new: support multiple source folders via 'sources' (list) or 'folder' (legacy string)
                sources = group.get('sources') or group.get('folders') or group.get('members')
                if not sources:
                    # backwards-compatible single-folder field
                    single = group.get('folder') or group.get('path') or group.get('name')
                    if single:
                        sources = [single]
                if not sources:
                    print(Fore.RED + f"Group entry missing sources/folder: {group}")
                    continue

                zip_name = group.get('zip_name') or group.get('archive_name') or group.get('name')
                if not zip_name:
                    print(Fore.RED + f"Group entry missing zip_name: {group}")
                    continue

                create_zip(sources, zip_name)

        elif choice == '3':
            print(Fore.YELLOW + "Restore functionality is not implemented yet.")

        elif choice == '4':
            print(Fore.BLUE + "Exiting..." + Style.RESET_ALL)
            sys.exit()

        else:
            print(Fore.RED + "Invalid choice, please try again." + Style.RESET_ALL)

if __name__ == "__main__":
    print(Fore.CYAN + f"Using backup root: {backup_root}")
    print(Fore.CYAN + f"Using archive destination: {archive_dest}")
    run_backup_app()
