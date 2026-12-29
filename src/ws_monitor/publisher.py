#!/usr/bin/env python

import datetime
import logging
import os
import pprint
import pwd
import re
import time
import argparse
import zmq
import json
import pynvml
import socket
import psutil
import shutil
from importlib.metadata import version, PackageNotFoundError

logger = logging.getLogger(__name__)

def resolve_username(proc: psutil.Process) -> str:
    """Return proc's owner, resolving rootless-Docker's remapped UIDs to the host user."""
    username = proc.username()
    if not username.isdigit():
        return username
    # A purely-numeric result means the UID has no /etc/passwd entry, which happens
    # when the process lives in a rootless-Docker user namespace (subuid remap).
    # The containerd-shim ancestor still runs as the real host user, so walk up to find it.
    for ancestor in proc.parents():
        try:
            ancestor_user = ancestor.username()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if not ancestor_user.isdigit():
            return ancestor_user
    return username

pynvml.nvmlInit()
def get_gpus_infos():
    deviceCount = pynvml.nvmlDeviceGetCount()
    gpu_infos = {}
    for i in range(deviceCount):
        handle = pynvml.nvmlDeviceGetHandleByIndex(i)
        util = pynvml.nvmlDeviceGetUtilizationRates(handle)
        mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
        procs = pynvml.nvmlDeviceGetComputeRunningProcesses(handle)
        user_mem_usageratio = {}
        top_users_proc = {}
        for proc in procs:
            try:
                procinfos = psutil.Process(proc.pid)
                user = resolve_username(procinfos)
                proc_creation_time = procinfos.create_time()
                top_proc_name = procinfos.name()
            except psutil.NoSuchProcess as e:
                logger.warning(f"Error getting process info for pid {proc.pid}")
                user = "???"
            if user not in user_mem_usageratio:
                user_mem_usageratio[user] = 0.0
            user_mem_usageratio[user] += proc.usedGpuMemory/mem.total
            if user not in top_users_proc or proc.usedGpuMemory > top_users_proc[user]["usedGpuMemory"]:
                top_users_proc[user] = {  "creation_time": proc_creation_time,
                                          "name" : top_proc_name,
                                          "usedGpuMemory" : proc.usedGpuMemory}
        #print(f"gpu user_mem_usageratio = {user_mem_usageratio}")
        gpu_infos[str(i)] = {   "name" : pynvml.nvmlDeviceGetName(handle),
                                "memory_size_bytes" : mem.total,
                                "stats" : { "gpu_proc_utilization_ratio" : util.gpu,
                                            "gpu_mem_util" : util.memory,
                                            "gpu_mem_fill_ratio" : 1-mem.free/mem.total,
                                            },
                                "memratio_by_user" : user_mem_usageratio,
                                "top_users_proc" : top_users_proc}
    return gpu_infos

def get_memory_usage_by_user_psutil():
    user_memory = {}

    for proc in psutil.process_iter(attrs=['username', 'memory_info']):
        try:
            username = proc.info['username']
            memory_info = proc.info['memory_info']
            if username and memory_info:
                # Convert memory usage to MB
                memory_used_mb = memory_info.rss
                user_memory[username] = user_memory.get(username, 0) + memory_used_mb
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    total_memory = psutil.virtual_memory().total

    # Calculate memory usage as a percentage for each user
    user_memory_percentage = {user: used / total_memory for user, used in user_memory.items()}
    return user_memory_percentage

_prev_cpu_seconds : dict[tuple[int, float], float] = {}  # (pid, create_time) -> cpu seconds at the previous sample
_prev_cpu_sample : tuple[float, float] | None = None  # (monotonic time, wall time) of the previous sample

def get_cpu_cores_by_user():
    """Average number of CPU cores each user kept busy since the previous call (empty on the
    first call). Processes that both start and end between two calls are missed."""
    global _prev_cpu_seconds, _prev_cpu_sample
    now_monotonic, now_wall = time.monotonic(), time.time()
    cpu_seconds_by_user = {}
    current = {}
    for proc in psutil.process_iter(attrs=['pid', 'create_time', 'cpu_times']):
        try:
            cpu_times = proc.info['cpu_times']
            if cpu_times is None:
                continue
            cpu_seconds = cpu_times.user + cpu_times.system
            key = (proc.info['pid'], proc.info['create_time'])
            current[key] = cpu_seconds
            if key in _prev_cpu_seconds:
                delta = cpu_seconds - _prev_cpu_seconds[key]
            elif _prev_cpu_sample is not None and proc.info['create_time'] >= _prev_cpu_sample[1]:
                delta = cpu_seconds  # started since the previous sample, so all of it is new
            else:
                continue
            if delta > 0:
                user = resolve_username(proc)
                cpu_seconds_by_user[user] = cpu_seconds_by_user.get(user, 0.0) + delta
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    elapsed = now_monotonic - _prev_cpu_sample[0] if _prev_cpu_sample is not None else None
    _prev_cpu_seconds, _prev_cpu_sample = current, (now_monotonic, now_wall)
    if not elapsed:
        return {}
    return {user: seconds/elapsed for user, seconds in cpu_seconds_by_user.items()}

def get_cpu_infos():
    return {    "cpu_utilization_ratio" : psutil.cpu_percent()/100,
                "cpu_mem_fill_ratio" : psutil.virtual_memory().used / psutil.virtual_memory().total,
                "memratio_by_user" : get_memory_usage_by_user_psutil(),
                "cores_by_user" : get_cpu_cores_by_user()}

def get_slurm_info():
    """Whether this machine is a Slurm node (slurmd is running), whether it's running a Slurm job, and whose."""
    is_node = has_job = False
    job_users = set()
    for proc in psutil.process_iter(attrs=['name']):
        if proc.info['name'] == "slurmd":
            is_node = True
        elif proc.info['name'] == "slurmstepd":
            try:
                # Titled "slurmstepd: [<job id>.<step>]". There can also be a "slurmstepd infinity", which isn't a job's.
                if re.match(r"slurmstepd: \[\d", " ".join(proc.cmdline())) is None:
                    continue
                has_job = True
                children = proc.children()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            # slurmstepd itself runs as root, the job's processes are its children
            for child in children:
                try:
                    job_users.add(resolve_username(child))
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
    job_users.discard("root")  # Slurm's own helper processes
    return {"is_node": is_node, "has_job": has_job, "job_users": sorted(job_users)}

def get_disk_info():
    total, used, free = shutil.disk_usage("/")
    return {"stats" : { "disk_total_size" : total,
                        "disk_used_size" : used,
                        "disk_free_size" : free,
                        "disk_usage_ratio" : 1-free/total}}

QUOTA_DUMP_FILE = "/var/lib/ws_monitor/quota_dump.txt"

def resolve_uid(uid: int) -> str:
    """Username for a UID, attributing rootless-Docker remapped UIDs (no passwd entry of their
    own) to the host user whose /etc/subuid range contains them, like resolve_username does
    for processes."""
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        pass
    try:
        with open("/etc/subuid") as f:
            for line in f:
                parts = line.strip().split(":")
                if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                    start, count = int(parts[1]), int(parts[2])
                    if start <= uid < start + count:
                        return parts[0]
    except OSError:
        pass
    return f"#{uid}"

def get_disk_usage_by_user(dump_file: str = QUOTA_DUMP_FILE):
    """Per-user disk usage from the `repquota -u -p` dump that wsmon-setup-quota's
    root cron job keeps refreshed, or None if quota monitoring isn't set up on this machine.
    Reading other users' quota usage needs root (native ext4 quotas or not), hence the dump
    file instead of querying the kernel from this unprivileged process."""
    try:
        timestamp = os.path.getmtime(dump_file)
        with open(dump_file) as f:
            lines = f.readlines()
    except OSError:
        return None
    used_bytes_by_user = {}
    device = None
    for line in lines:
        header = re.match(r"\*\*\* Report for user quotas on device (\S+)", line)
        if header:
            device = header.group(1)
        # Data rows: <user> <limit flags, e.g. "--"> <blocks used, in KiB> <soft> <hard> <grace> <files used> ...
        fields = line.split()
        if len(fields) < 3 or not re.fullmatch(r"[-+]{2}", fields[1]) or not fields[2].isdigit():
            continue
        used_kib = int(fields[2])
        if used_kib > 0:
            # repquota prints "#<uid>" for UIDs it couldn't name
            user = fields[0]
            if user.startswith("#") and user[1:].isdigit():
                user = resolve_uid(int(user[1:]))
            used_bytes_by_user[user] = used_bytes_by_user.get(user, 0) + used_kib * 1024
    total_bytes = None
    for partition in psutil.disk_partitions():
        if partition.device == device:
            total_bytes = shutil.disk_usage(partition.mountpoint).total
            break
    return {"timestamp": timestamp, "used_bytes_by_user": used_bytes_by_user, "total_bytes": total_bytes}

def get_ip(target_host: str = "10.254.254.254"):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0)
    try:
        # doesn't even have to be reachable
        s.connect((target_host.split(":")[0], 1))
        ip = s.getsockname()[0]
    except Exception as e:
        logger.warning(f"Error getting IP address: {type(e)}: {e}")
        ip = 'N/A'
    finally:
        s.close()
    return ip



def main() -> None:
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default=None, type=str, help="Address of the aggregator server.")
    ap.add_argument("--config", default=None, type=str, help="Config file to loadConfig file to load")
    ap.add_argument("--install-service", action="store_true",
                     help="Install and enable a systemd --user service that runs this publisher on boot, then exit.")
    args = vars(ap.parse_args())

    if args.pop("install_service"):
        import shlex
        import shutil as shutil_mod
        import sys
        from ws_monitor.service_install import install_user_service
        exec_parts = [shutil_mod.which("wsmon-publisher") or sys.argv[0]]
        if args["server"] is not None:
            exec_parts += ["--server", args["server"]]
        if args["config"] is not None:
            exec_parts += ["--config", os.path.abspath(args["config"])]
        install_user_service(service_name="wsmonitor-publisher",
                              description="WSMonitor Publisher",
                              exec_start=shlex.join(exec_parts))
        return

    if args["config"] is not None:
        import yaml
        with open(args["config"]) as f:
            conf = yaml.safe_load(f)
            conf.update({k:v for k,v in args.items() if v is not None})
            args = conf
    if args["server"] is None:
        args["server"] = "tcp://127.0.0.1:9452"

    logger.info(f"Publisher config:\n{pprint.pformat(args)}")

    system_state_topic = b'system_stats'
    pub_period_sec = 1.0
    ctx = zmq.Context()
    s = ctx.socket(zmq.PUB)
    s.connect(args["server"])


    logger.info(f"Starting broadcast on topic '{system_state_topic}'")
    time.sleep(1.0)

    session_id = int(time.time()*1000) # millisecond time
    try:
        ws_monitor_version = version("ws_monitor")
    except PackageNotFoundError:
        ws_monitor_version = None
    seq_num = 0

    while True:
        try:
            t0 = time.monotonic()
            data = {}
            data["session_id"] = session_id
            data["version"] = ws_monitor_version
            data["seq_num"] = seq_num
            data["hostname"] = socket.gethostname()
            data["ip"] = get_ip()
            data["gpu"] = get_gpus_infos()
            data["cpu"] = get_cpu_infos()
            data["slurm"] = get_slurm_info()
            data["disk"] = get_disk_info()
            data["disk_users"] = get_disk_usage_by_user()

            msg = json.dumps(data)
            s.send_multipart([system_state_topic, msg.encode("utf8")])
            # short wait so we don't hog the cpu
            tf = time.monotonic()
            sleep_duration = pub_period_sec-(tf-t0)
            if sleep_duration > 0:
                time.sleep(sleep_duration)
            else:
                logger.warning(f"Publisher is too slow, took {tf-t0:.3f}s")
            seq_num += 1
        except KeyboardInterrupt:
            logger.info("Received SIGINT")
            break

    logger.info("Waiting for message queues to flush...")
    time.sleep(0.5)
    logger.info("Exiting")


if __name__ == "__main__":
    main()
