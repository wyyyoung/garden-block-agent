"""Create a source archive with public AMap config and no local LLM credentials."""
import hashlib
import json
from pathlib import Path
import shutil
import zipfile

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'github-release'
DEST = OUTPUT / 'AHighgetCOM'
EXCLUDED = {'.git', '.conda-env', '.venv', 'node_modules', 'dist', '__pycache__', 'runtime', 'github-release'}


def env_values():
    from dotenv import dotenv_values
    return dotenv_values(ROOT / '.env')


def main():
    values = env_values()
    OUTPUT.mkdir(exist_ok=True)
    if DEST.exists():
        if DEST.resolve().parent != OUTPUT.resolve():
            raise RuntimeError('Unexpected export path')
        shutil.rmtree(DEST)
    DEST.mkdir()
    for folder in ('backend', 'frontend', 'shared', 'tools'):
        for path in (ROOT / folder).rglob('*'):
            relative = path.relative_to(ROOT)
            if not path.is_file() or any(p in EXCLUDED for p in relative.parts):
                continue
            if path.name.startswith('.env') or path.suffix in ('.pyc', '.log', '.lock'):
                continue
            target = DEST / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
    for name in ('README.md', '.gitignore', '.env.example', 'setup.ps1', 'start.ps1', 'stop.ps1'):
        shutil.copy2(ROOT / name, DEST / name)
    # Include boundaries and only the shipped seed graph, excluding user uploads.
    shutil.copytree(ROOT / 'data' / '32北京', DEST / 'data' / '32北京')
    knowledge = DEST / 'data' / '知识图谱'
    knowledge.mkdir(parents=True)
    seed_id = '20261113T123001467483Z_b9d15d9e3897'
    seed = json.loads((ROOT / 'data' / '知识图谱' / (seed_id + '.json')).read_text(encoding='utf-8-sig'))
    (knowledge / (seed_id + '.json')).write_text(json.dumps(seed, ensure_ascii=False, indent=2), encoding='utf-8')
    binding = {key: seed[key] for key in ('graphId', 'revision', 'contentHash', 'name')}
    (knowledge / '_binding.json').write_text(json.dumps(binding, ensure_ascii=False, indent=2), encoding='utf-8')
    manifest = []
    for path in sorted((ROOT / 'data').rglob('*.tif')):
        digest = hashlib.sha256()
        with path.open('rb') as source:
            for chunk in iter(lambda: source.read(1024*1024), b''):
                digest.update(chunk)
        manifest.append({'path': path.relative_to(ROOT).as_posix(), 'bytes': path.stat().st_size, 'sha256': digest.hexdigest()})
    (DEST / 'data' / 'raster-manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    # Never copy the working .env. Reconstruct the template from an explicit allowlist.
    lines = [key + '=' + str(values.get(key) or '') for key in (
        'AMAP_WEBSERVICE_KEY', 'AMAP_MCP_KEY', 'AMAP_JSAPI_KEY', 'AMAP_JSAPI_SECURITY_KEY')]
    lines += ['LLM_API_KEY=', 'LLM_BASE_URL=' + str(values.get('LLM_BASE_URL') or ''),
              'LLM_MODEL=' + str(values.get('LLM_MODEL') or 'qwen3.8-flash'),
              'DJANGO_SECRET_KEY=', 'DJANGO_DEBUG=1', 'DJANGO_ALLOWED_HOSTS=127.0.0.1,localhost']
    template = '\n'.join(lines) + '\n'
    (DEST / '.env.example').write_text(template, encoding='utf-8')
    # Compare every packaged file to actual private credential values without printing them.
    secrets = [str(v).encode() for k, v in values.items()
               if v and ('KEY' in k or 'TOKEN' in k or 'SECRET' in k) and not k.startswith('AMAP_')]
    count = 0
    for path in DEST.rglob('*'):
        if path.is_file():
            if path.name == '.env' or any(s in path.read_bytes() for s in secrets):
                raise RuntimeError('Private credential found in ' + str(path.relative_to(DEST)))
            if path.stat().st_size >= 100*1024*1024:
                raise RuntimeError('Oversized source file')
            count += 1
    archive = OUTPUT / 'AHighgetCOM-GitHub.zip'
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(DEST.rglob('*')):
            if path.is_file():
                bundle.write(path, path.relative_to(OUTPUT))
    print(f'Export complete: {count} files, {archive.stat().st_size} bytes. Private credential scan passed.')


if __name__ == '__main__':
    main()
