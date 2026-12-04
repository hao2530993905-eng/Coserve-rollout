"""调用已安装的原生求解器执行小型 CPU 检查，不调用模型服务。"""
import hashlib
import json
import os
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import gmsh

runtime = Path(os.environ['COSERVE_RUNTIME_ROOT'])
repo = Path(__file__).resolve().parents[3]
if os.name == 'nt':
    config_dir = Path(os.environ.get('COSERVE_CASTUDIO_TEMPLATE_DIR', Path.home() / '.coserve/castudio'))
    structural_config = json.loads((config_dir / 'structural-runtime.json').read_text(encoding='utf-8'))
    structural_python = structural_config['python']
    solver = structural_config['solver']
else:
    structural_python = str(runtime / 'envs/structural/bin/python')
    solver = str(runtime / 'envs/engineering/bin/ccx')
validation = runtime / 'validation'
validation.mkdir(exist_ok=True)
root = Path(tempfile.mkdtemp(prefix='solvers-', dir=validation))
report = {'passed': False, 'modelRequests': 0, 'directory': str(root), 'thermal': []}
processes = []
handles = []
# Match the original backend's Python encoding for UTF-8 solver artifacts.
os.environ['PYTHONUTF8'] = '1'
os.environ['PYTHONIOENCODING'] = 'utf-8'
try:
    for index in range(2):
        folder = root / f'thermal-{index}'
        folder.mkdir()
        source = folder / 'box.step'
        gmsh.initialize(interruptible=False)
        try:
            gmsh.option.setNumber('General.Terminal', 0)
            gmsh.model.occ.addBox(0, 0, 0, 20 + index * 10, 20, 5)
            gmsh.model.occ.synchronize()
            gmsh.write(str(source))
        finally:
            gmsh.finalize()
        request = {
            'schema_version': 1, 'device': 'cpu',
            'geometry': {'path': str(source), 'units': 'mm', 'sha256': hashlib.sha256(source.read_bytes()).hexdigest()},
            'simulation': {'base_material': {'name': 'test aluminum', 'k': 200, 'rho': 2700, 'cp': 900},
                           'environment_only': True, 'heat_sources': [], 'cooling': [],
                           'default_h': 10, 'ambient_C': 40, 'initial_C': 60,
                           'duration_s': 2, 'dt_s': 1, 'save_s': 1, 'mesh_size_m': .005},
        }
        (folder / 'request.json').write_text(json.dumps(request))
        log = (folder / 'solver.log').open('w')
        handles.append(log)
        process = subprocess.Popen([sys.executable, '-I', '-X', 'utf8', '-m', 'thermal_sim', 'run',
                                    str(folder / 'request.json'), '--output', str(folder / 'output')], stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        processes.append((process, folder, request['geometry']['sha256'], time.time()))
    assert all(process.poll() is None for process, *_ in processes), 'thermal processes must overlap'
    for process, folder, digest, started in processes:
        assert process.wait(timeout=240) == 0, (folder / 'solver.log').read_text()
        result = json.loads((folder / 'output/manifest.json').read_text())
        assert result['source_sha256'] == digest
        final_maximum = result['result']['stats'][-1]['maximum_C']
        assert 40 < final_maximum < 60, result['result']
        report['thermal'].append({'pid': process.pid, 'started': started, 'output': str(folder / 'output'),
                                  'final_maximum_C': final_maximum, 'source_sha256': digest})
    assert report['thermal'][0]['source_sha256'] != report['thermal'][1]['source_sha256']
    source = repo / 'castudio/resources/parametric/reference-cylinder.step'
    request = {'analysis': 'cylinder_shell', 'geometry': str(source),
               'geometry_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
               'mesh_size_mm': 60, 'axial_force_N': 1000, 'external_pressure_MPa': 0,
               'E_MPa': 70000, 'nu': .33, 'buckling': False}
    (root / 'structural-request.json').write_text(json.dumps(request))
    with (root / 'structural.log').open('w') as log:
        structural_process = subprocess.Popen([structural_python, '-m', 'structural_sim', 'run',
                                    str(root / 'structural-request.json'), '--output', str(root / 'structural'),
                                    '--solver', solver],
                                   stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        processes.append((structural_process, root, request['geometry_sha256'], time.time()))
        structural_process.wait(timeout=300)
    assert structural_process.returncode == 0, (root / 'structural.log').read_text()
    structural = json.loads((root / 'structural/manifest.json').read_text())
    assert structural['source_sha256'] == request['geometry_sha256']
    assert structural['summary']['balance_passed'], structural['summary']
    report['structural'] = {'output': str(root / 'structural'), 'summary': structural['summary']}
    report['passed'] = True
finally:
    for process, *_ in processes:
        if process.poll() is None:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], check=False, capture_output=True)
                process.wait(timeout=10)
                continue
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    for handle in handles:
        handle.close()
    (root / 'verification.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
