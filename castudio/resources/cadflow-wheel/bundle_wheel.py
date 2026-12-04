"""将指定构建目录中的 Windows 原生依赖打包进 CadFlow wheel。"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--build-root', type=Path,
                        default=Path(os.getenv('CADFLOW_BUILD_ROOT', Path(__file__).resolve().parent / '.build')))
    args = parser.parse_args()
    root = args.build_root.resolve()
    wheels = sorted((root / 'dist/wheel').glob('*.whl'))
    if len(wheels) != 1:
        parser.error(f'{root / "dist/wheel"} 必须包含一个待打包 wheel，实际为 {len(wheels)} 个')
    native = root / 'dist/cadflow_native_official_win'
    if not native.is_dir():
        parser.error(f'原生 DLL 目录不存在：{native}')
    output = root / 'dist/wheel_bundled'
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='cadflow-wheel-') as directory:
        with zipfile.ZipFile(wheels[0]) as archive:
            archive.extractall(directory)
        target = Path(directory) / 'cadflow'
        for library in native.glob('*.dll'):
            if library.name != 'cadflow_core.dll':
                shutil.copyfile(library, target / library.name)
        subprocess.run([sys.executable, '-m', 'wheel', 'pack', directory, '-d', str(output)], check=True)


if __name__ == '__main__':
    main()
