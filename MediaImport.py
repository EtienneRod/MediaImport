#!/usr/bin/env python3
import os
import json
import logging
import queue
import stat
import shutil
import shlex
import subprocess
import tempfile
import threading
import tomllib
from datetime import date
from pathlib import Path
from flask import Flask, request, jsonify
from plexapi.server import PlexServer
from pushover_complete import PushoverAPI

logging.basicConfig(format='%(asctime)s %(levelname)-8s %(message)s', level=logging.INFO, datefmt='%Y-%m-%d %H:%M:%S')
log = logging.getLogger('MediaImport')
VERSION = '2.3'

def csv(value):
    return [s.strip() for s in value.split(',') if s.strip()]

PLEX_URL = f"http://{os.getenv('PLEX_IP')}:{os.getenv('PLEX_PORT')}"
PLEX_TOKEN = os.getenv('PLEX_TOKEN')
PUSHOVER_KEY = os.getenv('PUSHOVER_KEY')
PUSHOVER_TOKEN = os.getenv('PUSHOVER_TOKEN')
FLASK_PORT = int(os.getenv('FLASK_PORT', '5000'))
VFQ_STRINGS = [s.casefold() for s in csv(os.getenv('VFQ_STRINGS', ''))]
CONFIG = os.getenv('MEDIAIMPORT_CONFIG', 'config/MediaImport.toml')
DRY_RUN = os.getenv('DRY_RUN', 'false').lower() in ('1', 'true', 'yes')
ULDAS_ENABLED = os.getenv('ULDAS_ENABLED', 'true').lower() in ('1', 'true', 'yes')
ULDAS_COMMAND = os.getenv('ULDAS_COMMAND', 'python3 /opt/ULDAS/ULDAS.py')
ULDAS_CONFIG = os.getenv('ULDAS_CONFIG', '/opt/ULDAS/config/config.yml')
ULDAS_MODEL = os.getenv('ULDAS_MODEL', 'small')
ULDAS_DEVICE = os.getenv('ULDAS_DEVICE', 'auto')
ULDAS_CONFIDENCE = float(os.getenv('ULDAS_CONFIDENCE', '0.90'))
ADMIN_TOKEN = os.getenv('MEDIAIMPORT_ADMIN_TOKEN')
LIBRARIES = ('Movies', 'Films', 'TV Shows', 'Séries TV')
IMPORT_LIBRARIES = tuple(csv(os.getenv('IMPORT_LIBRARIES', 'Films,Séries TV')))
app = Flask(__name__)
jobs = queue.Queue(maxsize=1000)
pending = set()
lock = threading.Lock()

def probe(path):
    result = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-show_chapters', '-of', 'json', str(path)], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)

def audio_language(stream):
    tags = {k.casefold(): str(v) for k, v in stream.get('tags', {}).items()}
    return tags.get('language', '').strip().casefold()


def unknown_audio(info):
    return [s for s in info['streams'] if s.get('codec_type') == 'audio'
            and audio_language(s) in ('', 'und', 'unknown', 'undefined', 'unk')]


def detect_languages(path, messages):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Not a regular media file: {path}')
    before = path.stat()
    source = probe(path)
    unknown = unknown_audio(source)
    if not unknown:
        return False
    if not ULDAS_ENABLED or DRY_RUN:
        messages.append(f'{"[DRY RUN] Would run" if DRY_RUN else "Disabled:"} ULDAS for {path.name}: {len(unknown)} unknown track(s)')
        return False
    if before.st_nlink != 1:
        raise ValueError(f'Refusing to replace hard-linked file: {path}')
    if path.suffix.lower() not in ('.mkv', '.mp4', '.m4v'):
        raise ValueError(f'ULDAS in-place format unsupported: {path}')
    # ULDAS accepts directories, so isolate one file on the same filesystem.
    with tempfile.TemporaryDirectory(prefix='.mediaimport-uldas-', dir=path.parent) as folder:
        staged = Path(folder) / path.name
        shutil.copy2(path, staged)
        cmd = shlex.split(ULDAS_COMMAND) + [
            '--config', ULDAS_CONFIG, '--once', '--directory', folder,
            '--no-remux-to-mkv', '--mp4-support', '--no-tracking',
            '--no-process-subtitles', '--no-process-external-subtitles',
            '--no-analyze-forced', '--no-sdh-detection', '--skip-update-check',
            '--model', ULDAS_MODEL, '--device', ULDAS_DEVICE,
            '--confidence-threshold', str(ULDAS_CONFIDENCE)]
        log.info('Running ULDAS for %s', path)
        subprocess.run(cmd, check=True)
        output = probe(staged)
        old, new = source['streams'], output['streams']
        if [(s.get('codec_type'), s.get('codec_name')) for s in old] != [(s.get('codec_type'), s.get('codec_name')) for s in new]:
            raise ValueError('ULDAS changed stream structure')
        if len(source.get('chapters', [])) != len(output.get('chapters', [])):
            raise ValueError('ULDAS changed chapter count')
        for a, b in zip(old, new):
            if a.get('codec_type') == 'audio' and a not in unknown and audio_language(a) != audio_language(b):
                raise ValueError('ULDAS changed an already known audio language')
        remaining = unknown_audio(output)
        resolved = len(unknown) - len(remaining)
        if not resolved:
            messages.append(f'ULDAS inconclusive: {path.name}; preserving original')
            return False
        current = path.stat()
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_nlink) != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_nlink):
            raise ValueError('Source changed during ULDAS processing')
        if (staged.stat().st_uid, staged.stat().st_gid) != (before.st_uid, before.st_gid):
            os.chown(staged, before.st_uid, before.st_gid)
        os.chmod(staged, stat.S_IMODE(before.st_mode))
        # Keep a fresh mtime so Plex can notice metadata changes.
        os.utime(staged, None)
        with staged.open('rb') as f:
            os.fsync(f.fileno())
        os.replace(staged, path)
        messages.append(f'ULDAS: {resolved} track(s) identified in {path.name}; {len(remaining)} still unknown')
        return True


def remove_part(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Not a regular media file: {path}')
    before = path.stat()
    if before.st_nlink != 1:
        raise ValueError(f'Refusing to replace hard-linked file: {path}')
    source = probe(path)
    streams = source['streams']
