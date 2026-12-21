from __future__ import annotations
import subprocess
from dataclasses import dataclass
@dataclass
class SensorArtifactStorage:
    volume_name:str='filin_sensor_capture'
    output_volume_name:str='filin_sensor_zeek'
    def _run(self,args):return subprocess.run(args,check=True,capture_output=True,text=True).stdout.strip()
    def pcap_exists(self,path):return self._run(['docker','run','--rm','-v',f'{self.volume_name}:/captures:ro','busybox','sh','-c',f'test -s /captures/{path}'])==''
    def pcap_size(self,path):return int(self._run(['docker','run','--rm','-v',f'{self.volume_name}:/captures:ro','busybox','sh','-c',f'wc -c < /captures/{path}']))
    def pcap_sha256(self,path):return self._run(['docker','run','--rm','-v',f'{self.volume_name}:/captures:ro','busybox','sha256sum',f'/captures/{path}']).split()[0]
    def run_zeek(self,pcap_path,run_id,attempt_id='attempt_001'):
        import re
        from pathlib import PurePosixPath

        if not all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", s) for s in (run_id, attempt_id)):
            raise ValueError("invalid_zeek_attempt_id")
        if not pcap_path or PurePosixPath(pcap_path).is_absolute() or ".." in PurePosixPath(pcap_path).parts:
            raise ValueError("invalid_capture_path")
        # mkdir без -p для самой попытки исключает повторное чтение старых журналов.
        command = [
            "docker", "run", "--rm", "-v", f"{self.volume_name}:/captures:ro",
            "-v", f"{self.output_volume_name}:/zeek-output", "zeek/zeek:7.0.5",
            "sh", "-c", 'mkdir -p "$1" && mkdir "$2" && cd "$2" && zeek -C -r "$3" LogAscii::use_json=T',
            "zeek", f"/zeek-output/{run_id}", f"/zeek-output/{run_id}/{attempt_id}", f"/captures/{pcap_path}",
        ]
        return subprocess.run(command,check=False,capture_output=True,text=True)
