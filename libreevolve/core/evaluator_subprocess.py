"""Local validator scripts, environment and process-tree management.

The evaluator owns launch decisions and re-exports these helpers for existing
callers. Local subprocess execution is not a security sandbox.
"""
from __future__ import annotations

import ctypes
import math
import os
import re
import signal
import subprocess
import time
from ctypes import wintypes
from typing import Callable

from libreevolve.core.config import VALIDATOR_FORBIDDEN_ENV_NAMES
from libreevolve.core.redaction import redact_sensitive_text

_DEFAULT_VALIDATOR_ENV_NAMES = ("SYSTEMROOT", "WINDIR", "TEMP", "TMP")
_TIMEOUT_CLEANUP_OUTPUT_MAX_CHARS = 2_000
_PROCESS_TERMINATE = 0x0001
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_LIMIT_JOB_TIME = 0x00000004
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
_WINDOWS_100NS_PER_SEC = 10_000_000
_WINDOWS_ERROR_NOT_ENOUGH_QUOTA = 1816
_JobObjectExtendedLimitInformation = 9
_JobObjectBasicAccountingInformation = 1
_WINDOWS_JOB_DRAIN_TIMEOUT_SEC = 2.0
_WINDOWS_JOB_DRAIN_POLL_SEC = 0.02


class _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", wintypes.DWORD),
        ("TotalProcesses", wintypes.DWORD),
        ("ActiveProcesses", wintypes.DWORD),
        ("TotalTerminatedProcesses", wintypes.DWORD),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


# Tamper-resistance prologue shared by the candidate-facing runners (#312).
# It runs before any non-builtin import so that a candidate file such as
# ``json.py`` or ``inspect.py`` in the working directory or next to the runner
# cannot replace the runner's own standard-library modules: the implicit
# ``''``/script-directory entry is dropped from ``sys.path`` first. The
# workspace is later inserted *after* the interpreter's standard-library
# entries (but before site-packages), so stdlib modules imported lazily by an
# evaluator still resolve to the real standard library while candidate
# modules keep precedence over third-party packages. This is defence in
# depth for honest evaluators, not a security sandbox: candidate code runs in
# the same interpreter and can still tamper with it at runtime.
# Post-exec core-dump suppression for CPU-limited runners (#645). ``execve``
# resets the Linux dumpable flag to 1, and a ``kernel.core_pattern`` pipe helper
# (systemd-coredump, apport) is invoked even when ``RLIMIT_CORE`` is 0. Clearing
# ``PR_SET_DUMPABLE`` in the final interpreter stops the kernel from producing
# any dump. It only runs when ``RLIMIT_CPU`` is finite, so uncapped runs are
# unchanged; on other platforms it is a no-op (``RLIMIT_CORE`` still applies).
_RUNNER_NO_COREDUMP_IF_CPU_LIMITED = (
    "def _libreevolve_no_coredump_if_cpu_limited():\n"
    "    import sys as _s\n"
    "    if not _s.platform.startswith('linux'): return\n"
    "    try:\n"
    "        import resource as _r\n"
    "        if _r.getrlimit(_r.RLIMIT_CPU)[0]==_r.RLIM_INFINITY: return\n"
    "        import ctypes as _c\n"
    "        _c.CDLL(None,use_errno=True).prctl(4,0,0,0,0)\n"
    "    except Exception:\n"
    "        pass\n"
    "_libreevolve_no_coredump_if_cpu_limited()\n"
    "del _libreevolve_no_coredump_if_cpu_limited\n"
)

_RUNNER_TRUSTED_PATH_PROLOGUE = (
    "import sys,os\n"
    "def _libreevolve_trusted_sys_path():\n"
    "    _here=None\n"
    "    if '__file__' in globals():\n"
    "        _here=os.path.normcase(os.path.realpath(os.path.dirname(os.path.abspath(__file__))))\n"
    "    _kept=[]\n"
    "    for _entry in sys.path:\n"
    "        if not _entry: continue\n"
    "        if _here is not None and os.path.normcase(os.path.realpath(os.path.abspath(_entry)))==_here: continue\n"
    "        _kept.append(_entry)\n"
    "    sys.path[:]=_kept\n"
    "_libreevolve_trusted_sys_path()\n"
    "del _libreevolve_trusted_sys_path\n"
)

_RUNNER_WORKSPACE_PATH_HELPER = (
    "import sysconfig\n"
    "def _libreevolve_resolved(entry):\n"
    "    return os.path.normcase(os.path.realpath(os.path.abspath(entry)))\n"
    "_libreevolve_stdlib_dirs={_libreevolve_resolved(_value) for _key,_value in sysconfig.get_paths().items() if _key in ('stdlib','platstdlib') and _value}\n"
    "def _libreevolve_is_stdlib_entry(entry):\n"
    "    if not entry: return False\n"
    "    resolved=_libreevolve_resolved(entry)\n"
    "    if resolved in _libreevolve_stdlib_dirs: return True\n"
    "    name=os.path.basename(resolved).lower()\n"
    "    if name in ('lib-dynload','dlls'): return True\n"
    "    return name.startswith('python') and name.endswith('.zip')\n"
    "def _insert_workspace_path(path):\n"
    "    if not path or path in sys.path: return\n"
    "    index=0\n"
    "    for position,entry in enumerate(sys.path):\n"
    "        if _libreevolve_is_stdlib_entry(entry): index=position+1\n"
    "    sys.path.insert(index,path)\n"
)

# Placeholder left in ``sys.argv`` once a runner has read its result path, so
# candidate code that inspects ``sys.argv`` does not learn where the trusted
# result envelope is written.
_RUNNER_RESULT_PATH_PLACEHOLDER = "<libreevolve-runner-owned-result>"

# Runner script executed in a temporary local subprocess. This is process
# separation, not a security sandbox.
# Uses importlib to load validate.py and calls evaluate(code). The evaluator
# return value is written to a runner-owned result file so stdout/stderr remain
# diagnostic-only channels.
_RUNNER = _RUNNER_TRUSTED_PATH_PROLOGUE + _RUNNER_NO_COREDUMP_IF_CPU_LIMITED + (
    "import sys,json,importlib.util,inspect,os,math,builtins,io\n"
    "sys.dont_write_bytecode=True\n"
    "def _install_network_policy():\n"
    "    _policy=os.environ.get('LIBREEVOLVE_VALIDATOR_NETWORK_POLICY','host')\n"
    "    if _policy!='deny': return\n"
    "    import socket as _socket\n"
    "    def _deny(*args,**kwargs):\n"
    "        raise OSError('validator network egress denied by libreevolve python_socket policy')\n"
    "    _socket.socket=_deny\n"
    "    _socket.create_connection=_deny\n"
    "    _socket.getaddrinfo=_deny\n"
    "    _socket.gethostbyname=_deny\n"
    "    _socket.gethostbyname_ex=_deny\n"
    "    _socket.gethostbyaddr=_deny\n"
    "    _socket.getnameinfo=_deny\n"
    "_install_network_policy()\n"
    "_result_nonce=os.environ.pop('LIBREEVOLVE_RESULT_NONCE',None)\n"
    "def _envelope(value):\n"
    "    if _result_nonce is not None: value['nonce']=_result_nonce\n"
    "    return value\n"
    "def _canonical_path(path):\n"
    "    absolute=os.path.abspath(path)\n"
    "    return os.path.normcase(os.path.realpath(absolute))\n"
    "workspace=_canonical_path(sys.argv[3])\n"
    "result_path=sys.argv[5]\n"
    f"sys.argv[5]={_RUNNER_RESULT_PATH_PLACEHOLDER!r}\n"
    "problem_root=_canonical_path(sys.argv[6])\n"
    "allowed_problem_files={_canonical_path(item) for item in json.loads(sys.argv[7])}\n"
    "held_out_roots=[_canonical_path(item) for item in json.loads(sys.argv[8])] if len(sys.argv)>8 else []\n"
    "with open(sys.argv[4],encoding='utf-8') as _stage_handle:\n"
    "    stage=json.load(_stage_handle)\n"
    "_rng_seed=stage.get('rng_seed') if isinstance(stage,dict) else None\n"
    "if _rng_seed is not None:\n"
    "    import random\n"
    "    _rng_seed=int(_rng_seed)\n"
    "    random.seed(_rng_seed)\n"
    "    try:\n"
    "        import numpy as _np\n"
    "        _np.random.seed(_rng_seed)\n"
    "    except Exception:\n"
    "        pass\n"
    "entrypoint=_canonical_path(sys.argv[1])\n"
    "validate_dir=os.path.dirname(entrypoint)\n"
    "allowed_problem_files.add(entrypoint)\n"
    "is_package=os.path.basename(entrypoint)=='__init__.py'\n"
) + _RUNNER_WORKSPACE_PATH_HELPER + (
    # Validators can request the core path normalizer without resolving imports
    # against candidate files. Import lazily so custom scorers can still use a
    # workspace module named libreevolve.
    "_trusted_path=sys.path.copy()\n"
    "def _load_candidate_path_normalizer():\n"
    "    previous=sys.path\n"
    "    try:\n"
    "        sys.path=_trusted_path.copy()\n"
    "        from libreevolve.core.candidate import normalize_candidate_path\n"
    "        return normalize_candidate_path\n"
    "    finally:\n"
    "        sys.path=previous\n"
    "_insert_workspace_path(workspace)\n"
    "for path in (problem_root if is_package else '', validate_dir):\n"
    "    if path and path not in sys.path: sys.path.insert(0,path)\n"
    "os.chdir(workspace)\n"
    "def _within(path,root):\n"
    "    try:\n"
    "        return os.path.commonpath([path,root])==root\n"
    "    except ValueError:\n"
    "        return False\n"
    "def _path_arg(value):\n"
    "    if isinstance(value,int): return None\n"
    "    try:\n"
    "        return _canonical_path(os.fsdecode(os.fspath(value)))\n"
    "    except (TypeError,ValueError,OSError):\n"
    "        return None\n"
    "def _problem_scope_violation(path):\n"
    "    if path is None: return None\n"
    "    resolved=_canonical_path(path)\n"
    "    if any(_within(resolved,root) for root in held_out_roots):\n"
    "        raise PermissionError('held-out evidence is not readable during search-time evaluation')\n"
    "    if not _within(resolved,problem_root): return None\n"
    "    if resolved in allowed_problem_files: return None\n"
    "    return os.path.relpath(resolved,problem_root)\n"
    "_real_open=builtins.open\n"
    "_real_io_open=io.open\n"
    "def _checked_open(file,*args,**kwargs):\n"
    "    violation=_problem_scope_violation(_path_arg(file))\n"
    "    if violation is not None:\n"
    "        raise PermissionError('problem-local evaluator dependency is not in declared provenance: '+violation)\n"
    "    return _real_open(file,*args,**kwargs)\n"
    "def _checked_io_open(file,*args,**kwargs):\n"
    "    violation=_problem_scope_violation(_path_arg(file))\n"
    "    if violation is not None:\n"
    "        raise PermissionError('problem-local evaluator dependency is not in declared provenance: '+violation)\n"
    "    return _real_io_open(file,*args,**kwargs)\n"
    "builtins.open=_checked_open\n"
    "io.open=_checked_io_open\n"
    "def _enforce_problem_module_scope():\n"
    "    for _name,_module in list(sys.modules.items()):\n"
    "        violation=_problem_scope_violation(_path_arg(getattr(_module,'__file__',None)))\n"
    "        if violation is not None:\n"
    "            raise PermissionError('problem-local evaluator module is not in declared provenance: '+violation)\n"
    "def _module_name(entrypoint, problem_root):\n"
    "    if os.path.basename(entrypoint)!='__init__.py': return 'v'\n"
    "    rel=os.path.relpath(os.path.dirname(entrypoint), problem_root)\n"
    "    parts=[] if rel=='.' else rel.split(os.sep)\n"
    "    if not parts or any(not part.isidentifier() for part in parts):\n"
    "        return '_libreevolve_validator_package'\n"
    "    return '.'.join(parts)\n"
    "module_name=_module_name(entrypoint, problem_root)\n"
    "submodules=[validate_dir] if is_package else None\n"
    "spec=importlib.util.spec_from_file_location(module_name,entrypoint,submodule_search_locations=submodules)\n"
    "mod=importlib.util.module_from_spec(spec)\n"
    "mod._load_candidate_path_normalizer=_load_candidate_path_normalizer\n"
    "sys.modules[module_name]=mod;spec.loader.exec_module(mod)\n"
    "_enforce_problem_module_scope()\n"
    "def _emit_contract_error(error,message):\n"
    "    with open(result_path,'w',encoding='utf-8') as handle:\n"
    "        handle.write(json.dumps({'ok':False,'error':error,'message':message}))\n"
    "    sys.exit(0)\n"
    "func=getattr(mod,'evaluate',None)\n"
    "if not callable(func):\n"
    "    _emit_contract_error('missing_validator_evaluate','validator module must define callable evaluate(code[, workspace[, stage]])')\n"
    "if inspect.iscoroutinefunction(func) or inspect.isgeneratorfunction(func) or inspect.isasyncgenfunction(func):\n"
    "    _emit_contract_error('unsupported_validator_evaluate_signature','validator evaluate must be a plain synchronous function')\n"
    "try:\n"
    "    signature=inspect.signature(func)\n"
    "except (TypeError,ValueError):\n"
    "    _emit_contract_error('unsupported_validator_evaluate_signature','cannot inspect validator evaluate signature')\n"
    "params=list(signature.parameters.values())\n"
    "_allowed_kinds=(inspect.Parameter.POSITIONAL_ONLY,inspect.Parameter.POSITIONAL_OR_KEYWORD)\n"
    "if len(params) not in (1,2,3) or any(param.kind not in _allowed_kinds for param in params):\n"
    "    _emit_contract_error('unsupported_validator_evaluate_signature',f'validator evaluate must have signature evaluate(code[, workspace[, stage]]), got {signature}')\n"
    "code=open(sys.argv[2],encoding='utf-8').read()\n"
    "result=func(*(code,workspace,stage)[:len(params)])\n"
    "_enforce_problem_module_scope()\n"
    "def _validate_json_value(value,path='$',active=None,depth=0,max_depth=100):\n"
    "    if depth > max_depth:\n"
    "        raise ValueError(f'JSON nesting exceeds maximum depth at {path}')\n"
    "    if isinstance(value,float) and not math.isfinite(value):\n"
    "        raise ValueError('Out of range float values are not JSON compliant')\n"
    "    if isinstance(value,dict):\n"
    "        active = set() if active is None else active\n"
    "        obj_id=id(value)\n"
    "        if obj_id in active:\n"
    "            raise ValueError(f'Circular reference detected at {path}')\n"
    "        active.add(obj_id)\n"
    "        try:\n"
    "            key_types=sorted({type(key).__name__ for key in value.keys() if not isinstance(key,str)})\n"
    "            if key_types:\n"
    "                raise TypeError('evaluator result keys must be strings; non_string_key_types='+','.join(key_types))\n"
    "            for key,item in value.items():\n"
    "                child = path + '.' + key.replace('\\\\','\\\\\\\\').replace('.', '\\\\.')\n"
    "                _validate_json_value(item,child,active,depth+1,max_depth)\n"
    "        finally:\n"
    "            active.remove(obj_id)\n"
    "        return\n"
    "    if isinstance(value,tuple):\n"
    "        raise TypeError(f'JSON value at {path} must use list, not tuple')\n"
    "    if isinstance(value,list):\n"
    "        active = set() if active is None else active\n"
    "        obj_id=id(value)\n"
    "        if obj_id in active:\n"
    "            raise ValueError(f'Circular reference detected at {path}')\n"
    "        active.add(obj_id)\n"
    "        try:\n"
    "            for index,item in enumerate(value):\n"
    "                _validate_json_value(item,f'{path}[{index}]',active,depth+1,max_depth)\n"
    "        finally:\n"
    "            active.remove(obj_id)\n"
    "try:\n"
    "    _validate_json_value(result)\n"
    "    payload=json.dumps(_envelope({'ok':True,'result':result}),allow_nan=False)\n"
    "except (TypeError,ValueError) as exc:\n"
    "    payload=json.dumps(_envelope({'ok':False,'error':'result_not_json_serializable','message':str(exc)}))\n"
    "with open(result_path,'w',encoding='utf-8') as handle:\n"
    "    handle.write(payload)\n"
)

_EMBEDDED_EVALUATE_RUNNER = _RUNNER_TRUSTED_PATH_PROLOGUE + _RUNNER_NO_COREDUMP_IF_CPU_LIMITED + (
    "import sys,json,importlib.util,inspect,os,math\n"
    "sys.dont_write_bytecode=True\n"
    "def _install_network_policy():\n"
    "    _policy=os.environ.get('LIBREEVOLVE_VALIDATOR_NETWORK_POLICY','host')\n"
    "    if _policy!='deny': return\n"
    "    import socket as _socket\n"
    "    def _deny(*args,**kwargs):\n"
    "        raise OSError('candidate evaluate network egress denied by libreevolve python_socket policy')\n"
    "    _socket.socket=_deny\n"
    "    _socket.create_connection=_deny\n"
    "    _socket.getaddrinfo=_deny\n"
    "    _socket.gethostbyname=_deny\n"
    "    _socket.gethostbyname_ex=_deny\n"
    "    _socket.gethostbyaddr=_deny\n"
    "    _socket.getnameinfo=_deny\n"
    "_install_network_policy()\n"
    "def _canonical_path(path):\n"
    "    absolute=os.path.abspath(path)\n"
    "    return os.path.normcase(os.path.realpath(absolute))\n"
    "workspace=_canonical_path(sys.argv[1])\n"
    "primary_path=_canonical_path(sys.argv[2])\n"
    "stage=json.loads(sys.argv[3])\n"
    "result_path=sys.argv[4]\n"
    f"sys.argv[4]={_RUNNER_RESULT_PATH_PLACEHOLDER!r}\n"
    "allowed_workspace_files={_canonical_path(item) for item in json.loads(sys.argv[5])}\n"
    "allowed_workspace_files.add(primary_path)\n"
    "held_out_roots=[_canonical_path(item) for item in json.loads(sys.argv[6])] if len(sys.argv)>6 else []\n"
    "_rng_seed=stage.get('rng_seed') if isinstance(stage,dict) else None\n"
    "if _rng_seed is not None:\n"
    "    import random\n"
    "    _rng_seed=int(_rng_seed)\n"
    "    random.seed(_rng_seed)\n"
    "    try:\n"
    "        import numpy as _np\n"
    "        _np.random.seed(_rng_seed)\n"
    "    except Exception:\n"
    "        pass\n"
    "def _emit(ok,result=None,error='',message=''):\n"
    "    payload={'ok':ok}\n"
    "    if ok: payload['result']=result\n"
    "    else:\n"
    "        payload['error']=error or 'candidate_evaluate_error'\n"
    "        payload['message']=message or payload['error']\n"
    "    with open(result_path,'w',encoding='utf-8') as handle:\n"
    "        handle.write(json.dumps(payload,allow_nan=False))\n"
    "os.chdir(workspace)\n"
) + _RUNNER_WORKSPACE_PATH_HELPER + (
    "_insert_workspace_path(workspace)\n"
    "def _within(path,root):\n"
    "    try:\n"
    "        return os.path.commonpath([path,root])==root\n"
    "    except ValueError:\n"
    "        return False\n"
    "def _path_arg(value):\n"
    "    if isinstance(value,int): return None\n"
    "    try:\n"
    "        return _canonical_path(os.fsdecode(os.fspath(value)))\n"
    "    except (TypeError,ValueError,OSError):\n"
    "        return None\n"
    "def _workspace_scope_violation(path):\n"
    "    if path is None: return None\n"
    "    resolved=_canonical_path(path)\n"
    "    if any(_within(resolved,root) for root in held_out_roots):\n"
    "        raise PermissionError('held-out evidence is not readable by candidate code')\n"
    "    if not _within(resolved,workspace): return None\n"
    "    if resolved in allowed_workspace_files: return None\n"
    "    return os.path.relpath(resolved,workspace)\n"
    "def _read_mode(args,kwargs):\n"
    "    mode=kwargs.get('mode', args[0] if args else 'r')\n"
    "    if not isinstance(mode,str): return True\n"
    "    return 'r' in mode or '+' in mode\n"
    "import builtins,io\n"
    "_real_open=builtins.open\n"
    "_real_io_open=io.open\n"
    "def _held_out_guard(file):\n"
    "    path=_path_arg(file)\n"
    "    if path is not None and any(_within(path,root) for root in held_out_roots):\n"
    "        raise PermissionError('held-out evidence is not readable by candidate code')\n"
    "def _checked_open(file,*args,**kwargs):\n"
    "    _held_out_guard(file)\n"
    "    violation=_workspace_scope_violation(_path_arg(file)) if _read_mode(args,kwargs) else None\n"
    "    if violation is not None:\n"
    "        raise PermissionError('candidate workspace file is not in materialized candidate manifest: '+violation)\n"
    "    return _real_open(file,*args,**kwargs)\n"
    "def _checked_io_open(file,*args,**kwargs):\n"
    "    _held_out_guard(file)\n"
    "    violation=_workspace_scope_violation(_path_arg(file)) if _read_mode(args,kwargs) else None\n"
    "    if violation is not None:\n"
    "        raise PermissionError('candidate workspace file is not in materialized candidate manifest: '+violation)\n"
    "    return _real_io_open(file,*args,**kwargs)\n"
    "builtins.open=_checked_open\n"
    "io.open=_checked_io_open\n"
    "def _enforce_workspace_module_scope():\n"
    "    for _name,_module in list(sys.modules.items()):\n"
    "        violation=_workspace_scope_violation(_path_arg(getattr(_module,'__file__',None)))\n"
    "        if violation is not None:\n"
    "            raise PermissionError('candidate workspace module is not in materialized candidate manifest: '+violation)\n"
    "try:\n"
    "    spec=importlib.util.spec_from_file_location('_libreevolve_candidate_embedded_evaluate',primary_path)\n"
    "    if spec is None or spec.loader is None:\n"
    "        _emit(False,error='candidate_import_error',message='candidate primary module could not be imported')\n"
    "        sys.exit(0)\n"
    "    mod=importlib.util.module_from_spec(spec)\n"
    "    sys.modules[spec.name]=mod\n"
    "    try:\n"
    "        spec.loader.exec_module(mod)\n"
    "        _enforce_workspace_module_scope()\n"
    "    except Exception as exc:\n"
    "        _emit(False,error='candidate_import_error',message=f'{exc.__class__.__name__}: {exc}')\n"
    "        sys.exit(0)\n"
    "    func=getattr(mod,'evaluate',None)\n"
    "    if not callable(func):\n"
    "        _emit(False,error='missing_candidate_evaluate',message='candidate primary module must define callable evaluate(eval_inputs)')\n"
    "        sys.exit(0)\n"
    "    if inspect.iscoroutinefunction(func) or inspect.isgeneratorfunction(func) or inspect.isasyncgenfunction(func):\n"
    "        _emit(False,error='unsupported_candidate_evaluate_signature',message='candidate evaluate(eval_inputs) must be a plain synchronous function')\n"
    "        sys.exit(0)\n"
    "    try:\n"
    "        signature=inspect.signature(func)\n"
    "    except (TypeError,ValueError):\n"
    "        _emit(False,error='unsupported_candidate_evaluate_signature',message='cannot inspect candidate evaluate(eval_inputs) signature')\n"
    "        sys.exit(0)\n"
    "    params=list(signature.parameters.values())\n"
    "    allowed=(inspect.Parameter.POSITIONAL_ONLY,inspect.Parameter.POSITIONAL_OR_KEYWORD)\n"
    "    if len(params)!=1 or params[0].kind not in allowed:\n"
    "        _emit(False,error='unsupported_candidate_evaluate_signature',message=f'candidate evaluate must have signature evaluate(eval_inputs), got {signature}')\n"
    "        sys.exit(0)\n"
    "    eval_inputs=stage.get('eval_inputs',{})\n"
    "    if not isinstance(eval_inputs,dict):\n"
    "        _emit(False,error='invalid_eval_inputs',message='eval_inputs must be a JSON object, got '+type(eval_inputs).__name__)\n"
    "        sys.exit(0)\n"
    "    result=func(eval_inputs)\n"
    "    _enforce_workspace_module_scope()\n"
    "except Exception as exc:\n"
    "    _emit(False,error='candidate_evaluate_error',message=f'{exc.__class__.__name__}: {exc}')\n"
    "    sys.exit(0)\n"
    "def _validate_json_value(value,path='$',active=None,depth=0,max_depth=100):\n"
    "    if depth > max_depth:\n"
    "        raise ValueError(f'JSON nesting exceeds maximum depth at {path}')\n"
    "    if isinstance(value,float) and not math.isfinite(value):\n"
    "        raise ValueError('Out of range float values are not JSON compliant')\n"
    "    if isinstance(value,dict):\n"
    "        active = set() if active is None else active\n"
    "        obj_id=id(value)\n"
    "        if obj_id in active:\n"
    "            raise ValueError(f'Circular reference detected at {path}')\n"
    "        active.add(obj_id)\n"
    "        try:\n"
    "            key_types=sorted({type(key).__name__ for key in value.keys() if not isinstance(key,str)})\n"
    "            if key_types:\n"
    "                raise TypeError('evaluator result keys must be strings; non_string_key_types='+','.join(key_types))\n"
    "            for key,item in value.items():\n"
    "                child = path + '.' + key.replace('\\\\','\\\\\\\\').replace('.', '\\\\.')\n"
    "                _validate_json_value(item,child,active,depth+1,max_depth)\n"
    "        finally:\n"
    "            active.remove(obj_id)\n"
    "        return\n"
    "    if isinstance(value,tuple):\n"
    "        raise TypeError(f'JSON value at {path} must use list, not tuple')\n"
    "    if isinstance(value,list):\n"
    "        active = set() if active is None else active\n"
    "        obj_id=id(value)\n"
    "        if obj_id in active:\n"
    "            raise ValueError(f'Circular reference detected at {path}')\n"
    "        active.add(obj_id)\n"
    "        try:\n"
    "            for index,item in enumerate(value):\n"
    "                _validate_json_value(item,f'{path}[{index}]',active,depth+1,max_depth)\n"
    "        finally:\n"
    "            active.remove(obj_id)\n"
    "try:\n"
    "    _validate_json_value(result)\n"
    "    _emit(True,result=result)\n"
    "except (TypeError,ValueError) as exc:\n"
    "    _emit(False,error='result_not_json_serializable',message=str(exc))\n"
)

_WINDOWS_VALIDATOR_BOOTSTRAP = (
    "import sys\n"
    "while '' in sys.path: sys.path.remove('')\n"
    "import os,runpy,time\n"
    "release=os.environ.pop('LIBREEVOLVE_VALIDATOR_RELEASE', '')\n"
    "deadline=time.monotonic()+10.0\n"
    "while release and not os.path.exists(release) and time.monotonic()<deadline:\n"
    "    time.sleep(0.005)\n"
    "if release and not os.path.exists(release):\n"
    "    raise SystemExit('validator release timeout')\n"
    "script=sys.argv[1]\n"
    "sys.argv=sys.argv[1:]\n"
    "runpy.run_path(script, run_name='__main__')\n"
)

_PREFLIGHT_RUNNER = _RUNNER_NO_COREDUMP_IF_CPU_LIMITED + (
    "import sys,json,importlib.util,inspect,os,builtins,io\n"
    "sys.dont_write_bytecode=True\n"
    "def _install_network_policy():\n"
    "    _policy=os.environ.get('LIBREEVOLVE_VALIDATOR_NETWORK_POLICY','host')\n"
    "    if _policy!='deny': return\n"
    "    import socket as _socket\n"
    "    def _deny(*args,**kwargs):\n"
    "        raise OSError('validator network egress denied by libreevolve python_socket policy')\n"
    "    _socket.socket=_deny\n"
    "    _socket.create_connection=_deny\n"
    "    _socket.getaddrinfo=_deny\n"
    "    _socket.gethostbyname=_deny\n"
    "    _socket.gethostbyname_ex=_deny\n"
    "    _socket.gethostbyaddr=_deny\n"
    "    _socket.getnameinfo=_deny\n"
    "_install_network_policy()\n"
    "path=sys.argv[1]\n"
    "def _canonical_path(path):\n"
    "    absolute=os.path.abspath(path)\n"
    "    return os.path.normcase(os.path.realpath(absolute))\n"
    "problem_root=_canonical_path(sys.argv[2])\n"
    "allowed_problem_files={_canonical_path(item) for item in json.loads(sys.argv[3])}\n"
    "def emit(ok,message='',error=''):\n"
    "    payload={'ok':ok,'message':message}\n"
    "    if error: payload['error']=error\n"
    "    print(json.dumps(payload))\n"
    "    sys.exit(0 if ok else 1)\n"
    "entrypoint=_canonical_path(path)\n"
    "validate_dir=os.path.dirname(entrypoint)\n"
    "allowed_problem_files.add(entrypoint)\n"
    "is_package=os.path.basename(entrypoint)=='__init__.py'\n"
    "for candidate in (problem_root if is_package else '', validate_dir):\n"
    "    if candidate and candidate not in sys.path: sys.path.insert(0,candidate)\n"
    "def _within(candidate,root):\n"
    "    try:\n"
    "        return os.path.commonpath([candidate,root])==root\n"
    "    except ValueError:\n"
    "        return False\n"
    "def _path_arg(value):\n"
    "    if isinstance(value,int): return None\n"
    "    try:\n"
    "        return _canonical_path(os.fsdecode(os.fspath(value)))\n"
    "    except (TypeError,ValueError,OSError):\n"
    "        return None\n"
    "def _problem_scope_violation(candidate):\n"
    "    if candidate is None: return None\n"
    "    resolved=_canonical_path(candidate)\n"
    "    if not _within(resolved,problem_root): return None\n"
    "    if resolved in allowed_problem_files: return None\n"
    "    return os.path.relpath(resolved,problem_root)\n"
    "_real_open=builtins.open\n"
    "_real_io_open=io.open\n"
    "def _checked_open(file,*args,**kwargs):\n"
    "    violation=_problem_scope_violation(_path_arg(file))\n"
    "    if violation is not None:\n"
    "        raise PermissionError('problem-local evaluator dependency is not in declared provenance: '+violation)\n"
    "    return _real_open(file,*args,**kwargs)\n"
    "def _checked_io_open(file,*args,**kwargs):\n"
    "    violation=_problem_scope_violation(_path_arg(file))\n"
    "    if violation is not None:\n"
    "        raise PermissionError('problem-local evaluator dependency is not in declared provenance: '+violation)\n"
    "    return _real_io_open(file,*args,**kwargs)\n"
    "builtins.open=_checked_open\n"
    "io.open=_checked_io_open\n"
    "def _enforce_problem_module_scope():\n"
    "    for _name,_module in list(sys.modules.items()):\n"
    "        violation=_problem_scope_violation(_path_arg(getattr(_module,'__file__',None)))\n"
    "        if violation is not None:\n"
    "            raise PermissionError('problem-local evaluator module is not in declared provenance: '+violation)\n"
    "def _module_name(entrypoint, problem_root):\n"
    "    if os.path.basename(entrypoint)!='__init__.py': return '_libreevolve_validator_preflight'\n"
    "    rel=os.path.relpath(os.path.dirname(entrypoint), problem_root)\n"
    "    parts=[] if rel=='.' else rel.split(os.sep)\n"
    "    if not parts or any(not part.isidentifier() for part in parts):\n"
    "        return '_libreevolve_validator_package_preflight'\n"
    "    return '.'.join(parts)\n"
    "module_name=_module_name(entrypoint, problem_root)\n"
    "submodules=[validate_dir] if is_package else None\n"
    "spec=importlib.util.spec_from_file_location(module_name,entrypoint,submodule_search_locations=submodules)\n"
    "if spec is None or spec.loader is None: emit(False,'cannot load module')\n"
    "module=importlib.util.module_from_spec(spec)\n"
    "try:\n"
    "    sys.modules[module_name]=module\n"
    "    spec.loader.exec_module(module)\n"
    "    _enforce_problem_module_scope()\n"
    "except SyntaxError as exc:\n"
    "    emit(False,f'syntax error: {exc}')\n"
    "except Exception as exc:\n"
    "    emit(False,f'import failed: {exc}')\n"
    "evaluate=getattr(module,'evaluate',None)\n"
    "if not callable(evaluate): emit(False,'missing callable evaluate','missing_validator_evaluate')\n"
    "if inspect.iscoroutinefunction(evaluate):\n"
    "    emit(False,'async evaluate functions are unsupported','unsupported_validator_evaluate_signature')\n"
    "if inspect.isgeneratorfunction(evaluate) or inspect.isasyncgenfunction(evaluate):\n"
    "    emit(False,'generator evaluate functions are unsupported','unsupported_validator_evaluate_signature')\n"
    "try:\n"
    "    signature=inspect.signature(evaluate)\n"
    "except (TypeError,ValueError):\n"
    "    emit(False,'cannot inspect evaluate signature','unsupported_validator_evaluate_signature')\n"
    "parameters=list(signature.parameters.values())\n"
    "bad_kind={inspect.Parameter.VAR_POSITIONAL,inspect.Parameter.VAR_KEYWORD,inspect.Parameter.KEYWORD_ONLY}\n"
    "if len(parameters) not in {1,2,3} or any(parameter.kind in bad_kind for parameter in parameters):\n"
    "    emit(False,f'unsupported evaluate signature {signature}','unsupported_validator_evaluate_signature')\n"
    "param_count=len(parameters)\n"
    "arg_count=3 if param_count >= 3 else (2 if param_count >= 2 else 1)\n"
    "try:\n"
    "    signature.bind(*([None]*arg_count))\n"
    "except TypeError:\n"
    "    emit(False,f'unsupported evaluate signature {signature}','unsupported_validator_evaluate_signature')\n"
    "emit(True)\n"
)


def _validator_env(allowlist: list[str]) -> dict[str, str]:
    env = {"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    for name in [*_DEFAULT_VALIDATOR_ENV_NAMES, *allowlist]:
        if name.upper() in VALIDATOR_FORBIDDEN_ENV_NAMES:
            continue
        found = _find_env(name)
        if found is not None:
            key, value = found
            env[key] = value
    # Remove differently cased overrides before setting the canonical names.
    flags = {"PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE"}
    env = {key: value for key, value in env.items() if key.upper() not in flags}
    env.update({name: "1" for name in flags})
    return env


def _validator_env_metadata(env: dict[str, str], allowlist: list[str]) -> dict:
    return {
        "policy": "minimal_allowlist",
        "default_keys": sorted(
            key for key in env if key.upper() in set(_DEFAULT_VALIDATOR_ENV_NAMES)
        ),
        "allowlist": sorted(allowlist),
        "provided_keys": sorted(env),
        "values_redacted": True,
    }


def _find_env(name: str) -> tuple[str, str] | None:
    if name in os.environ:
        return name, os.environ[name]
    upper = name.upper()
    for key, value in os.environ.items():
        if key.upper() == upper:
            return key, value
    return None


def _redact_secrets(text: str) -> str:
    if not text:
        return text
    return redact_sensitive_text(text)


def _bounded_diagnostic_stream(text: str, max_chars: int) -> tuple[str, dict]:
    redacted = _redact_secrets(text)
    stored = _truncate_diagnostic_text(redacted, max_chars)
    return stored, {
        "redacted": redacted != text,
        "redacted_chars": len(redacted),
        "stored_chars": len(stored),
        "truncated": len(stored) < len(redacted),
        "omitted_chars": max(0, len(redacted) - len(stored)),
    }


def _truncate_diagnostic_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 0:
        return ""
    suffix = "...<truncated>"
    if max_chars <= len(suffix):
        return suffix[:max_chars]
    return text[: max_chars - len(suffix)] + suffix


def _bounded_cleanup_output(stdout: str | None, stderr: str | None) -> dict:
    stored_stdout, stdout_meta = _bounded_diagnostic_stream(
        stdout or "", _TIMEOUT_CLEANUP_OUTPUT_MAX_CHARS
    )
    stored_stderr, stderr_meta = _bounded_diagnostic_stream(
        stderr or "", _TIMEOUT_CLEANUP_OUTPUT_MAX_CHARS
    )
    return {
        "stdout": stored_stdout,
        "stderr": stored_stderr,
        "stdout_diagnostics": stdout_meta,
        "stderr_diagnostics": stderr_meta,
    }


def _bounded_cleanup_error(exc: BaseException) -> dict:
    message = f"{exc.__class__.__name__}: {exc}"
    stored, diagnostics = _bounded_diagnostic_stream(
        message, _TIMEOUT_CLEANUP_OUTPUT_MAX_CHARS
    )
    return {"error": stored, "error_diagnostics": diagnostics}


def _terminate_process_tree(proc: subprocess.Popen) -> dict:
    result = {
        "pid": proc.pid,
        "attempted": True,
        "output_policy": {
            "policy": "redact_then_truncate",
            "max_chars": _TIMEOUT_CLEANUP_OUTPUT_MAX_CHARS,
        },
    }
    if proc.poll() is not None:
        result.update({"method": "already_exited", "returncode": proc.returncode})
        return result
    if os.name == "nt":
        result["method"] = "taskkill"
        try:
            completed = subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            result.update(
                {
                    "returncode": completed.returncode,
                    **_bounded_cleanup_output(completed.stdout, completed.stderr),
                }
            )
            if completed.returncode != 0:
                child_pids = _reported_taskkill_child_pids(
                    completed.stdout,
                    completed.stderr,
                    root_pid=proc.pid,
                )
                if child_pids:
                    result["reported_child_pids"] = child_pids
                    result["direct_child_kill"] = _terminate_windows_reported_pids(child_pids)
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            result.update({"fallback": "kill", **_bounded_cleanup_error(exc)})
            proc.kill()
    else:
        result["method"] = "killpg"
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            result["returncode"] = 0
        except ProcessLookupError:
            result.update({"returncode": 0, "already_exited": True})
        except OSError as exc:
            result.update({"fallback": "kill", **_bounded_cleanup_error(exc)})
            proc.kill()
    return result


def _reported_taskkill_child_pids(
    stdout: str | None,
    stderr: str | None,
    *,
    root_pid: int,
) -> list[int]:
    text = "\n".join(part for part in (stdout or "", stderr or "") if part)
    pids = sorted({int(value) for value in re.findall(r"\bPID\s+(\d+)\b", text)})
    return [pid for pid in pids if pid != root_pid]


def _terminate_windows_reported_pids(pids: list[int]) -> list[dict]:
    attempts = []
    for pid in pids:
        record: dict = {
            "pid": pid,
            "method": "taskkill_pid",
            "output_policy": {
                "policy": "redact_then_truncate",
                "max_chars": _TIMEOUT_CLEANUP_OUTPUT_MAX_CHARS,
            },
        }
        try:
            completed = subprocess.run(
                ["taskkill", "/PID", str(pid), "/F"],
                capture_output=True,
                text=True,
                timeout=5.0,
            )
            record.update(
                {
                    "returncode": completed.returncode,
                    **_bounded_cleanup_output(completed.stdout, completed.stderr),
                }
            )
            if completed.returncode != 0:
                record["fallback"] = "terminate_process"
                record["terminate_process"] = _terminate_windows_pid(pid)
        except (FileNotFoundError, subprocess.SubprocessError) as exc:
            record.update({"fallback": "terminate_process", **_bounded_cleanup_error(exc)})
            record["terminate_process"] = _terminate_windows_pid(pid)
        attempts.append(record)
    return attempts


def _terminate_windows_pid(pid: int) -> dict:
    result = {"pid": pid, "attempted": True, "method": "TerminateProcess"}
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(_PROCESS_TERMINATE, False, int(pid))
        if not handle:
            result["opened"] = False
            result["error"] = f"OpenProcess failed: {ctypes.get_last_error()}"
            return result
        result["opened"] = True
        try:
            ok = bool(kernel32.TerminateProcess(handle, 1))
            result["terminated"] = ok
            if not ok:
                result["error"] = f"TerminateProcess failed: {ctypes.get_last_error()}"
        finally:
            result["closed"] = bool(kernel32.CloseHandle(handle))
    except Exception as exc:
        result.update(_bounded_cleanup_error(exc))
    return result


def _assign_windows_kill_job(
    proc: subprocess.Popen,
    *,
    cpu_time_sec: float | None = None,
    memory_bytes: int | None = None,
):
    if os.name != "nt":
        return None
    assignment = {"attempted": True, "assigned": False, "kill_on_close": True}
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            assignment["error"] = f"CreateJobObjectW failed: {ctypes.get_last_error()}"
            return assignment
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if cpu_time_sec is not None:
            flags |= _JOB_OBJECT_LIMIT_JOB_TIME
            info.BasicLimitInformation.PerJobUserTimeLimit = int(
                math.ceil(float(cpu_time_sec) * _WINDOWS_100NS_PER_SEC)
            )
            assignment["cpu_time_limit_sec"] = float(cpu_time_sec)
        if memory_bytes is not None:
            flags |= _JOB_OBJECT_LIMIT_JOB_MEMORY
            info.JobMemoryLimit = int(memory_bytes)
            assignment["job_memory_limit_bytes"] = int(memory_bytes)
        info.BasicLimitInformation.LimitFlags = flags
        ok = kernel32.SetInformationJobObject(
            handle,
            _JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            assignment["error"] = f"SetInformationJobObject failed: {ctypes.get_last_error()}"
            kernel32.CloseHandle(handle)
            return assignment
        if not kernel32.AssignProcessToJobObject(handle, int(proc._handle)):
            assignment["error"] = f"AssignProcessToJobObject failed: {ctypes.get_last_error()}"
            kernel32.CloseHandle(handle)
            return assignment
        assignment.update({"assigned": True, "handle": handle})
        return assignment
    except Exception as exc:
        assignment.update(_bounded_cleanup_error(exc))
        return assignment


def _close_windows_job(assignment: dict) -> dict:
    result = {
        key: value for key, value in assignment.items()
        if key != "handle"
    }
    result.setdefault("closed", False)
    if not assignment.get("assigned") or "handle" not in assignment:
        return result
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        result["closed"] = bool(kernel32.CloseHandle(assignment["handle"]))
    except Exception as exc:
        result.update(_bounded_cleanup_error(exc))
    return result


def _drain_windows_job(
    assignment: dict,
    *,
    timeout_sec: float = _WINDOWS_JOB_DRAIN_TIMEOUT_SEC,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict:
    """Terminate every process in a Windows kill job and wait for them to exit.

    Closing a kill-on-close job terminates its processes asynchronously, so a
    background child may still hold a handle in the candidate directory when
    temporary-directory cleanup starts.  This waits a bounded time for the
    job's active process count to reach zero.  It never raises; failures are
    recorded in the returned dict.  It is a no-op off Windows.
    """
    result: dict = {"attempted": False}
    if os.name != "nt" or not assignment.get("assigned") or "handle" not in assignment:
        return result
    result.update({"attempted": True, "timeout_sec": timeout_sec, "drained": False})
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = assignment["handle"]
        if not kernel32.TerminateJobObject(handle, 1):
            result["terminate_error"] = f"TerminateJobObject failed: {ctypes.get_last_error()}"
        info = _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
        deadline = monotonic() + timeout_sec
        while True:
            ok = kernel32.QueryInformationJobObject(
                handle,
                _JobObjectBasicAccountingInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
                None,
            )
            if not ok:
                result["error"] = f"QueryInformationJobObject failed: {ctypes.get_last_error()}"
                return result
            result["active_processes"] = int(info.ActiveProcesses)
            if info.ActiveProcesses == 0:
                result["drained"] = True
                return result
            if monotonic() >= deadline:
                result["timed_out"] = True
                return result
            sleep(_WINDOWS_JOB_DRAIN_POLL_SEC)
    except Exception as exc:
        result.update(_bounded_cleanup_error(exc))
    return result


def _query_windows_job_usage(assignment: dict) -> dict:
    """Read CPU time and peak committed memory from a Windows job object."""
    result: dict = {"queried": False}
    if os.name != "nt" or not assignment.get("assigned") or "handle" not in assignment:
        return result
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        basic = _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
        if not kernel32.QueryInformationJobObject(
            assignment["handle"],
            _JobObjectBasicAccountingInformation,
            ctypes.byref(basic),
            ctypes.sizeof(basic),
            None,
        ):
            result["error"] = f"QueryInformationJobObject failed: {ctypes.get_last_error()}"
            return result
        extended = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        peak = None
        if kernel32.QueryInformationJobObject(
            assignment["handle"],
            _JobObjectExtendedLimitInformation,
            ctypes.byref(extended),
            ctypes.sizeof(extended),
            None,
        ):
            peak = int(extended.PeakJobMemoryUsed)
        result.update(
            {
                "queried": True,
                "cpu_user_sec": int(basic.TotalUserTime) / _WINDOWS_100NS_PER_SEC,
                "cpu_system_sec": int(basic.TotalKernelTime) / _WINDOWS_100NS_PER_SEC,
                "peak_job_memory_bytes": peak,
            }
        )
    except Exception as exc:
        result.update(_bounded_cleanup_error(exc))
    return result
