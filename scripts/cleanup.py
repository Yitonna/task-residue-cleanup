#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按「已删除的对话」回收其残留数据。

判据：workbuddy.db 的 sessions.deleted_at 非空 = 用户已删除该对话。

数据目录自动探测（优先级从高到低）：
  1. --data-dir 显式指定（可多次）
  2. 环境变量 WB_DATA_DIR / WORKBUDDY_DATA_DIR / WORKBUDDY_HOME
  3. 默认路径 ~/.workbuddy（国内版）、~/.workbuddy-ai（国际版）
  4. 用户目录、AppData 下的浅层扫描
  junction / symlink 会被解析到真实路径，去重后使用。

清理对象（仅针对已删除对话）：
  - changes-index/{session}.json       改动索引
  - changes-detail/{session}/          改动详情
  - workspace/sessions/{session}/      会话工作区（备份/快照元数据）
  - cwd 日期工作区                      过程文件与产物；整目录无可留内容则连目录一起删
  - logs/sandbox/{YYYYMMDD}/           沙箱日志（可选，按天数，不按会话）

保留规则：
  - 用户自己的项目目录（clone 进来、带 README/package.json 等标志）→ 整目录跳过
  - cwd 之外的一切（用户拖进来的素材原件、present_files 搬出去的成品）→ 绝不触碰
  - 会话期间生成、且不在产物索引中的中间文件 → 视为过程文件清理
  - 目录名不是「YYYY-MM-DD-HH-mm-ss」的 cwd（可能是用户的项目/技能目录）→ 跳过
  - 仍被其他未删除对话引用的 cwd → 跳过

产物默认也删（用户约定：产物还留在工作区＝不需要），但报告中用 ★ 标注供核对。
默认 dry-run，只出报告，不删任何东西。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime

IS_WIN = os.name == 'nt'
HOME = os.path.expanduser('~')

DATE_DIR_RE = re.compile(r'^\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}$')
DAY_DIR_RE = re.compile(r'^\d{8}$')
JUNK_PATTERNS = (
    '.tmp', '.temp', '.bak', '.old', '.log', '.pyc', '.cache',
    '__pycache__', '.pytest_cache', '.ds_store', 'thumbs.db',
    '.workbuddy', '.codebuddy', '.git-ai-tmp',
)
# 精确匹配的垃圾名（走后缀匹配会误伤正常文件，如 xxxnul）
JUNK_EXACT = frozenset({'nul', 'desktop.ini'})
DEFAULT_SUBDIRS = ('.workbuddy', '.workbuddy-ai')
ENV_VARS = ('WB_DATA_DIR', 'WORKBUDDY_DATA_DIR', 'WORKBUDDY_HOME')
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SKILL_DIR = os.path.dirname(SCRIPT_DIR)


def human(n: float) -> str:
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return '%.1f %s' % (n, unit)
        n /= 1024
    return '%.1f GB' % n


def dir_stat(path: str) -> tuple[int, int]:
    """返回 (文件数, 总字节)。"""
    if os.path.isfile(path):
        try:
            return 1, os.path.getsize(path)
        except OSError:
            return 0, 0
    files = 0
    total = 0
    for dp, _dn, fn in os.walk(path):
        for f in fn:
            try:
                total += os.path.getsize(os.path.join(dp, f))
                files += 1
            except OSError:
                pass
    return files, total


def dir_size(path: str) -> int:
    return dir_stat(path)[1]


def make_target(path: str, kind: str) -> dict:
    files, size = dir_stat(path)
    return {'path': path, 'kind': kind, 'size': size, 'files': files}


# ---------------------------------------------------------------- 回收站反查
def recycle_index(drive: str) -> set[str]:
    """解析某盘回收站的 $I 元数据，返回其中记录的原始路径集合（小写规范化）。

    只看文件名会漏 —— Windows 会把回收站条目改名成 $R1D0M0Y 之类的短名，
    唯一可靠的对应关系在 $I 文件里（含原始完整路径）。
    """
    out: set[str] = set()
    base = drive + os.sep + '$Recycle.Bin'
    if not os.path.isdir(base):
        return out
    try:
        sids = os.listdir(base)
    except OSError:
        return out
    for sid in sids:
        sd = os.path.join(base, sid)
        if not os.path.isdir(sd):
            continue
        try:
            names = os.listdir(sd)
        except OSError:
            continue
        for nm in names:
            if not nm.startswith('$I'):
                continue
            fp = os.path.join(sd, nm)
            try:
                with open(fp, 'rb') as f:
                    raw = f.read(4096)
            except OSError:
                continue
            # $I 格式：8B 版本头 + 8B 大小 + 8B 删除时间 + 4B 路径字节数 + UTF-16LE 路径
            try:
                if len(raw) >= 28:
                    n = int.from_bytes(raw[24:28], 'little')
                    if 0 < n < 1024:
                        s = raw[28:28 + n * 2].decode('utf-16-le', 'ignore')
                        s = s.split('\x00')[0].strip()
                        if s:
                            out.add(os.path.normcase(s))
            except Exception:
                continue
    return out


# ---------------------------------------------------------------- 数据目录探测
def probe_db(root: str) -> dict | None:
    """校验目录是否为可用的 WorkBuddy 数据根，并检查 schema 兼容性。"""
    db = os.path.join(root, 'workbuddy.db')
    if not os.path.isfile(db):
        return None
    try:
        con = sqlite3.connect('file:%s?mode=ro' % db.replace('\\', '/'), uri=True)
        try:
            tabs = {r[0] for r in con.execute(
                "select name from sqlite_master where type='table'")}
            cols = ({r[1] for r in con.execute('PRAGMA table_info(sessions)')}
                    if 'sessions' in tabs else set())
        finally:
            con.close()
    except Exception:
        return None
    if 'sessions' not in tabs:
        return None
    return {'db': db, 'has_deleted_at': 'deleted_at' in cols}


def guess_edition(path: str) -> str:
    low = path.lower()
    if 'workbuddy-ai' in low or 'workbuddy_ai' in low:
        return '国际版'
    if 'workbuddy' in low:
        return '国内版'
    return '未知版本'


def discover(cli_dirs: list[str] | None) -> tuple[list[dict], list[str]]:
    """按优先级探测数据目录，返回 (profiles, notes)。"""
    notes: list[str] = []
    cands: list[tuple[str, str]] = []

    for d in (cli_dirs or []):
        cands.append(('命令行 --data-dir', d))
    for var in ENV_VARS:
        v = os.environ.get(var)
        if v:
            cands.append(('环境变量 %s' % var, v))
    for sub in DEFAULT_SUBDIRS:
        cands.append(('默认路径', os.path.join(HOME, sub)))

    # 浅层扫描：应对用户把数据目录挪到别处、或改了目录名的情况
    for base in (HOME, os.environ.get('APPDATA', ''), os.environ.get('LOCALAPPDATA', '')):
        if not base or not os.path.isdir(base):
            continue
        try:
            for nm in os.listdir(base):
                if 'workbuddy' in nm.lower() or 'codebuddy' in nm.lower():
                    cands.append(('扫描', os.path.join(base, nm)))
        except OSError:
            pass

    profiles, seen = [], set()
    for source, path in cands:
        if not path or not os.path.isdir(path):
            continue
        try:
            real = os.path.realpath(path)
        except OSError:
            real = path
        key = os.path.normcase(real)
        if key in seen:
            continue
        info = probe_db(real)
        if not info:
            continue
        seen.add(key)
        linked = '' if os.path.normcase(path) == os.path.normcase(real) else path
        profiles.append({'edition': guess_edition(real), 'root': real,
                         'linked': linked, 'source': source, **info})

    if not profiles:
        tried = '；'.join(sorted({p for _, p in cands})) or '(无)'
        notes.append('没有探测到 WorkBuddy 数据目录。请用 --data-dir <目录> 指定'
                     '（该目录下应含 workbuddy.db）。已尝试：' + tried[:500])
    return profiles, notes


def load_sessions(db: str) -> tuple[list[dict], list[dict]]:
    con = sqlite3.connect('file:%s?mode=ro' % db.replace('\\', '/'), uri=True)
    try:
        rows = list(con.execute(
            'select id, cwd, title, created_at, deleted_at from sessions'))
    finally:
        con.close()
    deleted, alive = [], []
    for sid, cwd, title, created, dele in rows:
        item = {'id': sid,
                'cwd': (cwd or '').replace('/', os.sep),
                'title': (title or '').strip(),
                'created_at': created or 0,
                'deleted_at': dele}
        (deleted if dele else alive).append(item)
    return deleted, alive


# ---------------------------------------------------------------- 单会话分析
def read_artifact_names(root: str, sid: str) -> set[str]:
    p = os.path.join(root, 'artifact-index', '%s.json' % sid)
    names: set[str] = set()
    if not os.path.isfile(p):
        return names
    try:
        data = json.load(open(p, encoding='utf-8'))
        for a in data.get('artifacts', []) or []:
            for k in ('name', 'title', 'path', 'filePath'):
                v = a.get(k)
                if isinstance(v, str) and v.strip():
                    names.add(os.path.basename(v.replace('/', os.sep)))
    except Exception:
        pass
    return names


def is_project_dir(path: str) -> bool:
    """判断一个目录是否是「用户自己的项目」——整目录跳过，不清理。

    识别依据：常见项目标志文件/目录。
    """
    try:
        entries = set(os.listdir(path))
    except OSError:
        return False
    marks = {'readme.md', 'readme.txt', 'readme', 'package.json', 'pyproject.toml',
             'setup.py', 'requirements.txt', 'cargo.toml', 'go.mod', 'pom.xml',
             'build.gradle', '.git', 'makefile', 'cmakelists.txt', 'index.html'}
    return bool(entries & marks)


def classify(name: str, mtime: float, created_ms: int, whitelist: set[str]) -> str:
    """keep=用户项目/素材  artifact=本会话产物(也删,报告标注)  delete=过程垃圾  unsure=待定

    判定依据是「文件的来源与归属」，不是时间早晚：

    - 用户从 workbuddy 目录之外拖进来的素材原件，**不会**被复制进会话工作区，
      因此素材天然安全（脚本只删 cwd 内部的东西）。
    - cwd 内部的东西按定义都是会话期间产生的：要么是 workbuddy 内部目录、
      要么是 AI 生成的中间文件、要么是本会话产物。
    - 所以这里不再用「早于会话 1 小时 = 素材」这种反直觉的时间阈值
      （它会把外部 clone 进来的项目误判成素材而永远清不掉）。
    """
    low = name.lower()
    if low in JUNK_EXACT:
        # Windows 保留名 / 系统垃圾，精确匹配（nul 不能走后缀匹配，否则 xxxnul 会误伤）
        return 'delete'
    if any(low == j or low.endswith(j) for j in JUNK_PATTERNS):
        return 'delete'
    if name in whitelist:
        return 'artifact'
    if name.startswith('.'):
        # .workbuddy 等 workbuddy 内部目录/文件
        return 'delete'
    created_s = (created_ms / 1000.0) if created_ms > 1e11 else float(created_ms or 0)
    if created_s and mtime < created_s:
        # 会话开始前就存在（外部 clone 的项目、用户预先放好的资料）→ 保留，不当垃圾清
        return 'keep'
    # 会话期间生成的、且不在产物索引里 → 过程文件
    return 'delete'


def analyse_session(root: str, sess: dict, alive_cwds: set[str], aggressive: bool,
                    cwd_whitelist: dict[str, set], purge_index: bool) -> dict:
    sid = sess['id']
    plan = {'session': sess, 'targets': [], 'keeps': [], 'unsure': [],
            'skipped': [], 'artifacts': []}

    for sub in ('changes-index', 'artifact-index'):
        p = os.path.join(root, sub, '%s.json' % sid)
        if not os.path.isfile(p):
            continue
        # artifact-index 默认保留：它是唯一能证明「这个对话产出过哪些文件」的记录，
        # 删掉后再跑 --aggressive 就会失去标注能力，可能误删产物。
        if sub == 'artifact-index' and not purge_index:
            plan['keeps'].append({'path': p, 'size': dir_size(p), 'why': '产物索引(追溯用)'})
            continue
        plan['targets'].append(make_target(p, sub))

    for sub, kind in (('changes-detail', 'changes-detail'),
                      (os.path.join('workspace', 'sessions'), 'session-workspace')):
        p = os.path.join(root, sub, sid)
        if os.path.isdir(p):
            plan['targets'].append(make_target(p, kind))

    cwd = sess['cwd']
    if not cwd or not os.path.isdir(cwd):
        return plan
    base = os.path.basename(cwd.rstrip(os.sep))
    if not DATE_DIR_RE.match(base):
        plan['skipped'].append({'cwd': cwd, 'why': '目录名不是日期格式，可能是你的项目/技能目录'})
        return plan
    if os.path.normcase(cwd) in alive_cwds:
        plan['skipped'].append({'cwd': cwd, 'why': '该工作区仍被未删除的对话使用'})
        return plan

    whitelist = set(cwd_whitelist.get(os.path.normcase(cwd), set()))
    verdicts = []
    for entry in sorted(os.listdir(cwd)):
        fp = os.path.join(cwd, entry)
        try:
            mt = os.path.getmtime(fp)
        except OSError:
            continue
        verdicts.append((fp, entry, classify(entry, mt, sess['created_at'] or 0, whitelist)))

    # 用户自己的项目目录（clone 下来的、带 README/package.json 等标志）→ 整目录跳过
    project_dirs = []
    for fp, e, v in verdicts:
        if os.path.isdir(fp) and not os.path.islink(fp) and is_project_dir(fp):
            project_dirs.append((fp, e))
    if project_dirs:
        for fp, e in project_dirs:
            plan['skipped'].append({
                'cwd': fp,
                'why': '看起来是你的项目目录（有 README / package.json 等标志），整目录不动'})
        verdicts = [(fp, e, v) for fp, e, v in verdicts
                    if not any(os.path.normcase(fp) == os.path.normcase(p) for p, _ in project_dirs)]

    kept = [(fp, e) for fp, e, v in verdicts if v == 'keep']
    unsure = [(fp, e) for fp, e, v in verdicts if v == 'unsure']
    deletable = [(fp, e) for fp, e, v in verdicts if v in ('delete', 'artifact')]
    arts = [(fp, e) for fp, e, v in verdicts if v == 'artifact']

    if not kept and not unsure:
        # 整个工作区都可回收（含空目录与产物）→ 连目录一起删，不留空壳
        plan['targets'].append(make_target(cwd, 'cwd-workspace'))
    else:
        for fp, _e in deletable:
            plan['targets'].append(make_target(fp, 'cwd-junk'))
        for fp, _e in kept:
            plan['keeps'].append({'path': fp, 'size': dir_size(fp),
                                  'why': '会话开始前就存在(你的资料/项目)'})
        for fp, _e in unsure:
            if aggressive:
                plan['targets'].append(make_target(fp, 'cwd-unsure(aggressive)'))
            else:
                plan['unsure'].append({'path': fp, 'size': dir_size(fp)})
    for fp, _e in arts:
        plan['artifacts'].append({'path': fp, 'size': dir_size(fp)})
    return plan

def analyse_sandbox_logs(root: str, days: int) -> list[dict]:
    base = os.path.join(root, 'logs', 'sandbox')
    if not os.path.isdir(base):
        return []
    cutoff = time.time() - days * 86400
    out = []
    for d in os.listdir(base):
        p = os.path.join(base, d)
        if not (os.path.isdir(p) and DAY_DIR_RE.match(d)):
            continue
        try:
            day = time.mktime(time.strptime(d, '%Y%m%d'))
        except ValueError:
            continue
        if day < cutoff:
            out.append(make_target(p, 'sandbox-logs(%s)' % d))
    return out


# ---------------------------------------------------------------- 删除（跨平台）
def has_trash(path: str) -> bool:
    if IS_WIN:
        drive = os.path.splitdrive(os.path.abspath(path))[0]
        return bool(drive) and os.path.isdir(drive + os.sep + '$Recycle.Bin')
    return True


def _win_recycle(paths: list[str]) -> bool:
    import ctypes
    import ctypes.wintypes as wt

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [('hwnd', wt.HWND), ('wFunc', wt.UINT), ('pFrom', wt.LPCWSTR),
                    ('pTo', wt.LPCWSTR), ('fFlags', ctypes.c_uint16),
                    ('fAnyOperationsAborted', wt.BOOL),
                    ('hNameMappings', ctypes.c_void_p), ('lpszProgressTitle', wt.LPCWSTR)]

    op = SHFILEOPSTRUCTW()
    op.wFunc = 3                                    # FO_DELETE
    op.pFrom = '\0'.join(paths) + '\0\0'
    op.fFlags = 0x40 | 0x10 | 0x04 | 0x400           # ALLOWUNDO|NOCONFIRM|SILENT|NOERRORUI
    try:
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        return rc == 0 and not op.fAnyOperationsAborted
    except Exception:
        return False


def _posix_trash(paths: list[str]) -> bool:
    if sys.platform == 'darwin':
        trash = os.path.join(HOME, '.Trash')
    else:
        trash = os.path.join(HOME, '.local', 'share', 'Trash', 'files')
    os.makedirs(trash, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    ok = True
    for p in paths:
        dst = os.path.join(trash, '%s-%s' % (stamp, os.path.basename(p.rstrip(os.sep))))
        try:
            shutil.move(p, dst)
        except Exception:
            ok = False
    return ok


def send_to_trash(paths: list[str]) -> bool:
    if not paths:
        return True
    return _win_recycle(paths) if IS_WIN else _posix_trash(paths)


def destroy(paths: list[str]) -> list[str]:
    failed = []
    for p in paths:
        try:
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, ignore_errors=False)
            elif os.path.exists(p):
                os.remove(p)
        except Exception as e:
            failed.append('%s (%s)' % (p, e))
    return failed


# ---------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser(description='回收已删除对话的残留数据（默认只预览）')
    ap.add_argument('--data-dir', action='append', metavar='DIR',
                    help='显式指定数据目录（可多次）；该目录下应有 workbuddy.db')
    ap.add_argument('--list-dirs', action='store_true', help='只探测并列出数据目录后退出')
    ap.add_argument('--apply', action='store_true', help='真正执行删除')
    ap.add_argument('--aggressive', action='store_true', help='无法判定的文件也一并清理')
    ap.add_argument('--edition', choices=['cn', 'ai', 'both'], default='both',
                    help='cn=国内版 ai=国际版 both=全部（默认）')
    ap.add_argument('--force-permanent', action='store_true',
                    help='目标盘没有回收站时也允许永久删除（不可还原）')
    ap.add_argument('--sandbox-logs-days', type=int, default=0,
                    help='顺带清 logs/sandbox 下超过 N 天的日期目录（0=不动）')
    ap.add_argument('--purge-index', action='store_true',
                    help='连 artifact-index 一起删（默认保留，用于追溯产物与安全判定）')
    ap.add_argument('--json', action='store_true')
    args = ap.parse_args()

    profiles, notes = discover(args.data_dir)
    for n in notes:
        print('[i] %s' % n)

    if args.list_dirs:
        print('\n探测到的 WorkBuddy 数据目录：')
        for p in profiles:
            lnk = '  [链接自 %s]' % p['linked'] if p['linked'] else ''
            warn = '' if p['has_deleted_at'] else '  [警告] 缺少 sessions.deleted_at，不可用'
            print('  %s  (%s)%s  来源：%s%s'
                  % (p['root'], p['edition'], lnk, p['source'], warn))
        if not profiles:
            print('  （无）')
        return 0

    if args.edition == 'cn':
        profiles = [p for p in profiles if p['edition'] != '国际版']
    elif args.edition == 'ai':
        profiles = [p for p in profiles if p['edition'] == '国际版']
    profiles = [p for p in profiles if p['has_deleted_at']]
    if not profiles:
        print('没有可用的数据目录，退出。可用 --list-dirs 排查。')
        return 1

    grand_total, all_targets, report_lines, summary = 0, [], [], []
    all_keeps: list[tuple[str, dict]] = []
    all_skips: list[tuple[str, dict]] = []

    for prof in profiles:
        root = prof['root']
        deleted, alive = load_sessions(prof['db'])
        alive_cwds = {os.path.normcase(s['cwd']) for s in alive if s['cwd']}

        # 同一 cwd 可能被多个已删对话共用 → 合并它们的产物白名单，避免互相误删
        cwd_whitelist: dict[str, set] = {}
        for s in deleted:
            if s['cwd']:
                cwd_whitelist.setdefault(os.path.normcase(s['cwd']), set()).update(
                    read_artifact_names(root, s['id']))

        plans = [analyse_session(root, s, alive_cwds, args.aggressive,
                                 cwd_whitelist, args.purge_index) for s in deleted]
        log_targets = analyse_sandbox_logs(root, args.sandbox_logs_days) \
            if args.sandbox_logs_days else []

        # 同一路径可能被多个已删对话重复计入 → 去重
        prof_targets, seen = [], set()
        for t in [t for pl in plans for t in pl['targets']] + log_targets:
            k = os.path.normcase(t['path'])
            if k not in seen:
                seen.add(k)
                prof_targets.append(t)

        size = sum(t['size'] for t in prof_targets)
        grand_total += size
        all_targets += prof_targets

        kept = sum(k['size'] for pl in plans for k in pl['keeps'])
        unsure = sum(u['size'] for pl in plans for u in pl['unsure'])
        art_list = [a for pl in plans for a in pl['artifacts']]
        art_size = sum(a['size'] for a in art_list)

        skip_agg: dict[str, dict] = {}
        for pl in plans:
            for sk in pl['skipped']:
                key = os.path.normcase(sk['cwd'])
                slot = skip_agg.setdefault(key, {'cwd': sk['cwd'], 'why': sk['why'], 'n': 0})
                slot['n'] += 1
        all_keeps += [(prof['edition'], k) for pl in plans for k in pl['keeps']
                      if k.get('why') != '产物索引(追溯用)']
        all_skips += [(prof['edition'], v) for v in skip_agg.values()]

        summary.append({'edition': prof['edition'], 'root': root,
                        'source': prof['source'], 'linked': prof['linked'],
                        'deleted_sessions': len(deleted), 'alive_sessions': len(alive),
                        'reclaimable': size, 'kept': kept, 'unsure': unsure,
                        'artifacts': len(art_list), 'artifact_size': art_size,
                        'skipped_dirs': len(skip_agg),
                        'skipped_refs': sum(v['n'] for v in skip_agg.values()),
                        'sandbox_logs': sum(t['size'] for t in log_targets)})

        report_lines.append('## %s  %s' % (prof['edition'], root))
        report_lines.append('')
        if prof['linked']:
            report_lines.append('数据目录由链接解析而来：`%s`' % prof['linked'])
        report_lines.append('来源：%s' % prof['source'])
        report_lines.append('')
        report_lines.append('已删除对话 **%d** 个 / 未删除 **%d** 个，可回收 **%s**'
                            % (len(deleted), len(alive), human(size)))
        if art_list:
            report_lines.append('其中**产物 %d 个 / %s**——按约定「产物仍在工作区＝不需要」一并删除，'
                                '如需保留请先从工作区移出' % (len(art_list), human(art_size)))
        if log_targets:
            report_lines.append('其中沙箱日志 %s（按天数清理，不归属单个对话）'
                                % human(sum(t['size'] for t in log_targets)))
        report_lines.append('')
        for pl in plans:
            if not pl['targets'] and not pl['unsure'] and not pl['artifacts']:
                continue
            s = pl['session']
            sub = sum(t['size'] for t in pl['targets'])
            report_lines.append('### %s  %s  （%s）' % (
                time.strftime('%Y-%m-%d %H:%M', time.localtime((s['deleted_at'] or 0) / 1000)),
                s['title'][:40] or '(无标题)', human(sub)))
            report_lines.append('    cwd: %s' % (s['cwd'] or '(无)'))
            for t in pl['targets']:
                report_lines.append('    - 删 %-56s %10s' % (t['path'], human(t['size'])))
            for a in pl['artifacts']:
                report_lines.append('    ★ 产物 %-54s %10s' % (a['path'], human(a['size'])))
            for k in pl['keeps']:
                report_lines.append('    + 留 %-56s %10s  (%s)'
                                    % (k['path'], human(k['size']), k['why']))
            for u in pl['unsure']:
                report_lines.append('    ? 待定 %-55s %10s' % (u['path'], human(u['size'])))
            report_lines.append('')
        if skip_agg:
            report_lines.append('### 跳过的目录（未做任何改动）')
            for v in skip_agg.values():
                report_lines.append('    ! %-56s 被 %d 个已删对话引用  (%s)'
                                    % (v['cwd'], v['n'], v['why']))
            report_lines.append('')
        if log_targets:
            report_lines.append('### 沙箱日志（按天数）')
            for t in log_targets:
                report_lines.append('    - 删 %-56s %10s' % (t['path'], human(t['size'])))
            report_lines.append('')

    if args.json:
        print(json.dumps({'profiles': summary,
                          'targets': [{'path': t['path'], 'kind': t['kind'],
                                       'size': t['size']} for t in all_targets],
                          'apply': args.apply}, ensure_ascii=False, indent=2))
    else:
        print('=' * 78)
        print('  已删除对话 · 残留回收%s'
              % ('（执行模式）' if args.apply else '（预览模式，未删任何东西）'))
        print('=' * 78)
        for s in summary:
            print('\n[%s] %s' % (s['edition'], s['root']))
            print('  数据目录来源：%s%s' % (s['source'],
                  '（链接自 %s）' % s['linked'] if s['linked'] else ''))
            print('  已删除对话 %d 个 / 未删除 %d 个'
                  % (s['deleted_sessions'], s['alive_sessions']))
            print('  可回收 %s   保留(你的项目/素材) %s   待定 %s'
                  % (human(s['reclaimable']), human(s['kept']), human(s['unsure'])))
            if s['artifacts']:
                print('  其中产物 %d 个 / %s（仍留在工作区 → 按约定一并删除）'
                      % (s['artifacts'], human(s['artifact_size'])))
            print('  跳过 %d 个目录（共被引用 %d 次，均未改动）'
                  % (s['skipped_dirs'], s['skipped_refs']))
        print('\n合计可回收：%s' % human(grand_total))
        if all_targets:
            print('\n前 25 条将删除的路径：')
            for t in all_targets[:25]:
                print('  - %-64s %10s  [%s]' % (t['path'], human(t['size']), t['kind']))
            if len(all_targets) > 25:
                print('  ... 其余 %d 项见报告文件' % (len(all_targets) - 25))

    # ---- 执行 + 逐条实测复核
    results = []
    if args.apply and all_targets:
        by_drive: dict[str, list[dict]] = {}
        for t in all_targets:
            key = os.path.splitdrive(os.path.abspath(t['path']))[0].upper() if IS_WIN else '/'
            by_drive.setdefault(key, []).append(t)

        for drive, items in by_drive.items():
            no_trash = not has_trash(items[0]['path'])
            if no_trash and not args.force_permanent:
                for t in items:
                    results.append({'target': t, 'state': 'skipped-no-trash'})
                continue
            if no_trash:
                destroy([t['path'] for t in items])
            else:
                if not send_to_trash([t['path'] for t in items]):
                    destroy([t['path'] for t in items])
            # 不信返回值，只认磁盘实况（send2trash 存在假报错）
            for t in items:
                results.append({'target': t,
                                'state': 'gone' if not os.path.exists(t['path']) else 'left'})

        # 用 $I 元数据反查，区分「可还原」与「永久删除」
        idx_cache: dict[str, set] = {}
        for r in results:
            if r['state'] != 'gone':
                continue
            drive = os.path.splitdrive(os.path.abspath(r['target']['path']))[0].upper()
            if not drive:
                r['state'] = 'gone'
                continue
            if drive not in idx_cache:
                idx_cache[drive] = recycle_index(drive)
            r['state'] = 'recycled' if os.path.normcase(r['target']['path']) in idx_cache[drive] \
                else 'purged'

        freed = sum(r['target']['size'] for r in results
                    if r['state'] in ('recycled', 'purged'))
        n_ok = len([r for r in results if r['state'] in ('recycled', 'purged')])
        n_left = len([r for r in results if r['state'] == 'left'])
        n_skip = len([r for r in results if r['state'] == 'skipped-no-trash'])

        print('\n处理结果：成功 %d 项 / 释放 %s' % (n_ok, human(freed)))
        if n_skip:
            drives = sorted({os.path.splitdrive(os.path.abspath(r['target']['path']))[0].upper()
                             for r in results if r['state'] == 'skipped-no-trash'})
            print('  [!] %s 没有回收站（删了不可还原），已跳过 %d 项 / %s'
                  % ('/'.join(drives), n_skip,
                     human(sum(r['target']['size'] for r in results
                               if r['state'] == 'skipped-no-trash'))))
            print('      确认要删，加 --force-permanent 重跑')
        if n_left:
            print('  [x] %d 项删除后仍存在（可能被占用或文件系统异常），见报告' % n_left)
            for r in [r for r in results if r['state'] == 'left'][:5]:
                print('      ', r['target']['path'])

    out_dir = os.path.join(SKILL_DIR, 'reports')
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')

    body: list[str] = []
    if args.apply and results:
        n_ok = len([r for r in results if r['state'] in ('recycled', 'purged')])
        n_left = len([r for r in results if r['state'] == 'left'])
        n_skip = len([r for r in results if r['state'] == 'skipped-no-trash'])
        n_rec = len([r for r in results if r['state'] == 'recycled'])
        n_pur = len([r for r in results if r['state'] == 'purged'])
        freed = sum(r['target']['size'] for r in results
                    if r['state'] in ('recycled', 'purged'))
        nfiles = sum(r['target'].get('files', 0) for r in results
                     if r['state'] in ('recycled', 'purged'))
        rec_drives = sorted({os.path.splitdrive(os.path.abspath(r['target']['path']))[0].upper()
                             for r in results if r['state'] == 'recycled' and IS_WIN})
        pur_drives = sorted({os.path.splitdrive(os.path.abspath(r['target']['path']))[0].upper()
                             for r in results if r['state'] == 'purged' and IS_WIN})

        body += ['# 清理删除任务残留 · 清理记录', '',
                 '- 执行时间：%s' % datetime.now().strftime('%Y-%m-%d %H:%M'),
                 '- 结果：共 %d 项，成功 **%d** 项；未清理 %d 项；跳过 %d 项'
                 % (len(results), n_ok, n_left, n_skip),
                 '- 释放空间：约 **%s**，共 %d 个文件' % (human(freed), nfiles), '',
                 '## 可还原性（务必看清）', '',
                 '- 移入回收站、**可还原**：**%d** 项%s'
                 % (n_rec, '（%s）' % '/'.join(rec_drives) if rec_drives else ''),
                 '- **永久删除、不可还原**：**%d** 项%s'
                 % (n_pur, '（%s —— 这些卷没有 $Recycle.Bin，可移动盘/网络盘默认如此）'
                    % '/'.join(pur_drives) if pur_drives else ''), '',
                 '## 明细', '',
                 '| # | 大小 | 文件 | 路径 | 类型 | 结果 |',
                 '|---|------|------|------|------|------|']
        label = {'recycled': '已清理（可还原）', 'purged': '已清理（**永久删除**）',
                 'left': '**未清理**', 'skipped-no-trash': '跳过（无回收站）'}
        for i, r in enumerate(results, 1):
            t = r['target']
            body.append('| %d | %s | %d | `%s` | %s | %s |'
                        % (i, human(t['size']), t.get('files', 0), t['path'],
                           t['kind'], label.get(r['state'], r['state'])))

        if n_left:
            body += ['', '## 未能清理的目录', '',
                     '| 路径 | 可能原因 | 建议 |', '|------|----------|------|']
            for r in [x for x in results if x['state'] == 'left']:
                body.append('| `%s` | 被进程占用，或文件系统目录项损坏（表现为命名/删除都失败、'
                            '`RemoveDirectoryW` 报成功但条目仍在） | 关闭占用程序后重试；'
                            '若该盘是移动盘，重新插拔；仍不行需管理员执行 `chkdsk X: /f` 修复索引'
                            '（执行前确认重要文件已备份） |' % r['target']['path'])

        body += ['', '## 如何还原', '',
                 '**只有标记「已清理（可还原）」的 %d 项能从回收站还原：**' % n_rec, '',
                 '1. 打开桌面「回收站」',
                 '2. 按「删除日期」或「原位置」排序',
                 '3. 找到对应条目 → 右键「还原」', '',
                 '> 标记「永久删除」的 %d 项**无法还原** —— 它们位于没有回收站的卷。' % n_pur,
                 '> 另外，一旦清空回收站，即使「可还原」的条目也无法恢复。', '']

        if all_keeps or all_skips:
            body += ['## 未清理的内容（有意保留）', '',
                     '| 路径 | 原因 |', '|------|------|']
            for _ed, k in all_keeps:
                body.append('| `%s` | %s |' % (k['path'], k['why']))
            for _ed, v in all_skips:
                body.append('| `%s` | %s（被 %d 个已删对话引用） |'
                            % (v['cwd'], v['why'], v['n']))
            body.append('')

        body += ['## 技术备注', '',
                 '- 判断依据：`workbuddy.db` 的 `sessions` 表，`deleted_at` 非空即已删除对话。',
                 '- 删除结果**一律以磁盘实测为准**（`os.path.exists`），不采信删除函数的返回值 ——'
                 ' 底层接口存在假报错现象。',
                 '- 「可还原 / 永久删除」由**解析回收站 `$I` 元数据**反查得出；'
                 '不能按文件名匹配，Windows 会把回收站条目改名为 `$R1D0M0Y` 这类短名。',
                 '- junction / symlink 已解析为真实路径并去重（避免同一目录被算两次或被误删）。',
                 '- 产物按用户约定一并清理：产物仍留在工作区 = 不需要。', '',
                 '---', '', '## 附：执行前的预览清单', '']

    else:
        body += ['# 清理删除任务残留 · 预览报告 %s' % stamp, '',
                 '模式：预览（未删除任何东西）', '']

    body.append('\n'.join(report_lines))
    path = os.path.join(out_dir, 'cleanup-%s.md' % stamp)
    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(body) + '\n')
    if not args.json:
        print('\n报告已保存：%s' % os.path.normpath(path))
        if not args.apply:
            print('确认无误后加 --apply 执行；无回收站的盘需再加 --force-permanent。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
