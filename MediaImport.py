#!/usr/bin/env python3
import os
import json
import logging
from logging.handlers import RotatingFileHandler
import sys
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

VERSION = '2.5.3'
CONFIG = Path(__file__).resolve().parent / 'config' / 'MediaImport.toml'

def csv(value):
    return [s.strip() for s in (value.split(',') if isinstance(value, str) else value) if s.strip()]

with CONFIG.open('rb') as f:
    config = tomllib.load(f)

general = config['General']
LOG_FILE = CONFIG.parent / general.get('LogFile', 'MediaImporter.log')
handler = RotatingFileHandler(LOG_FILE, maxBytes=general.get('LogMaxBytes', 10 * 1024 * 1024), backupCount=general.get('LogBackupCount', 5), encoding='utf-8')
logging.basicConfig(format='%(asctime)s %(levelname)-8s %(message)s', level=general['LogLevel'].upper(), datefmt='%Y-%m-%d %H:%M:%S', handlers=[handler], force=True)
log = logging.getLogger('MediaImport')

# Capture uncaught Python exceptions after logging has been initialized.
def log_uncaught(exc_type, exc_value, traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        return
    log.critical('Unhandled exception', exc_info=(exc_type, exc_value, traceback))

sys.excepthook = log_uncaught


class WebhookAccessFilter(logging.Filter):
    def filter(self, record):
        # Accepted jobs have their own application logs. Keep HTTP errors visible.
        message = record.getMessage()
        return not ('"POST /webhook/plex HTTP/' in message and '" 200 ' in message)

logging.getLogger('werkzeug').addFilter(WebhookAccessFilter())
plex_config = config['Plex']
PLEX_URL = f"{plex_config['Scheme']}://{plex_config['Host']}:{plex_config['Port']}"
PLEX_TOKEN = plex_config['Token']
PLEX_TIMEOUT = plex_config['Timeout']
WEBHOOK_TIMEOUT = plex_config['WebhookTimeout']
PUSHOVER_KEY = config['Pushover']['Key']
PUSHOVER_TOKEN = config['Pushover']['Token']
PUSHOVER_ENABLED = config['Pushover']['Enabled'] is True
if type(config['Pushover']['Enabled']) is not bool:
    log.warning('Pushover.Enabled must be a TOML boolean; notifications disabled')
FLASK_HOST = config['Flask']['Host']
FLASK_PORT = config['Flask']['Port']
REMOVE_VFF_ENABLED = config['RemoveVFF']['Enabled']
VFQ_STRINGS = [s.casefold() for s in csv(config['RemoveVFF']['VFQ_STRINGS'])]
FRENCH_CODES = [s.casefold() for s in csv(config['RemoveVFF']['FrenchLanguageCodes'])]
DRY_RUN = config['General']['DryRun']
ULDAS_ENABLED = config['ULDAS']['Enabled']
ULDAS_COMMAND = config['ULDAS']['Command']
ULDAS_MODEL = config['ULDAS']['Model']
ULDAS_DEVICE = config['ULDAS']['Device']
ULDAS_CONFIDENCE = config['ULDAS']['Confidence']
ADMIN_TOKEN = config['Security']['AdminToken']
LABELING_ENABLED = config['Labeling']['Enabled']
LIBRARIES = tuple(csv(config['Labeling']['Libraries']))
IMPORT_LIBRARIES = tuple(csv(config['Webhook']['ImportLibraries']))
app = Flask(__name__)
jobs = queue.Queue(maxsize=config['General']['QueueSize'])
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
        # JSON is valid YAML; generate an isolated ULDAS config from TOML.
        runtime_config = Path(folder) / 'uldas-runtime.yml'
        runtime_config.write_text(json.dumps({
            'path': [folder],
            'whisper_model': ULDAS_MODEL,
            'device': ULDAS_DEVICE,
            'confidence_threshold': ULDAS_CONFIDENCE,
            'remux_to_mkv': False,
            'mp4_support': True,
            'process_subtitles': False,
            'process_external_subtitles': False,
            'analyze_forced_subtitles': False,
            'detect_sdh_subtitles': False,
            'reprocess_all': False,
            'reprocess_all_subtitles': False,
            'dry_run': False,
            'webhook_enabled': False,
            'ignore_tags': [],
        }, indent=2), encoding='utf-8')
        cmd = shlex.split(ULDAS_COMMAND) + [
            '--config', str(runtime_config), '--once', '--directory', folder,
            '--no-remux-to-mkv', '--mp4-support', '--no-tracking',
            '--no-process-subtitles', '--no-process-external-subtitles',
            '--no-analyze-forced', '--no-sdh-detection', '--skip-update-check',
            '--model', ULDAS_MODEL, '--device', ULDAS_DEVICE,
            '--confidence-threshold', str(ULDAS_CONFIDENCE)]
        log.info('Running ULDAS for %s', path)
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors='replace') as process:
            for line in process.stdout:
                log.info('ULDAS: %s', line.rstrip())
            if process.wait():
                raise subprocess.CalledProcessError(process.returncode, cmd)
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
    if unknown_audio(source):
        log.warning('Skipping RemoveVFF: unresolved audio in %s', path)
        return None
    vfq, other = [], []
    for stream in streams:
        if stream.get('codec_type') != 'audio':
            continue
        tags = {k.casefold(): str(v) for k,v in stream.get('tags', {}).items()}
        language = tags.get('language', '').casefold()
        title = tags.get('title', '')
        log.info('Audio %s: %s - %s', stream['index'], title, language)
        if language not in FRENCH_CODES:
            continue
        matched = next((s for s in VFQ_STRINGS if s in title.casefold()), None)
        if matched:
            log.info('Audio %s classified VFQ: matched %r', stream['index'], matched)
            vfq.append(stream['index'])
        else:
            other.append(stream['index'])
    log.info('VFQ streams=%s; non-VFQ French streams=%s', vfq, other)
    if not vfq:
        log.info('No VFQ detected; preserving all audio tracks')
        return None
    if not other:
        log.info('No non-VFQ French tracks to remove')
        return None
    log.info('Selected audio streams for removal: %s', other)
    if DRY_RUN:
        return f'[DRY RUN] Would remove audio streams {other} from {path.name}'
    fd, temp = tempfile.mkstemp(prefix='.mediaimport-', suffix=path.suffix, dir=path.parent)
    os.close(fd)
    try:
        cmd = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-xerror', '-y', '-i', str(path), '-map', '0']
        for index in other:
            cmd += ['-map', f'-0:{index}']
        cmd += ['-map_metadata', '0', '-map_chapters', '0', '-c', 'copy', temp]
        subprocess.run(cmd, capture_output=True, text=True, check=True)
        output = probe(temp)
        expected = [(s.get('codec_type'), s.get('codec_name')) for s in streams if s['index'] not in other]
        actual = [(s.get('codec_type'), s.get('codec_name')) for s in output['streams']]
        if expected != actual or len(source.get('chapters', [])) != len(output.get('chapters', [])):
            raise ValueError('Output stream or chapter validation failed')
        if os.path.getsize(temp) == 0:
            raise ValueError('Empty output file')
        d1 = source.get('format', {}).get('duration')
        d2 = output.get('format', {}).get('duration')
        if d1 not in (None, 'N/A') and d2 not in (None, 'N/A') and abs(float(d1)-float(d2)) > 2:
            raise ValueError('Output duration differs by more than two seconds')
        current = path.stat()
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns):
            raise ValueError('Source changed during processing')
        tstat = os.stat(temp)
        if (tstat.st_uid, tstat.st_gid) != (before.st_uid, before.st_gid):
            os.chown(temp, before.st_uid, before.st_gid)
        os.chmod(temp, stat.S_IMODE(before.st_mode))
        os.utime(temp, ns=(before.st_atime_ns, before.st_mtime_ns))
        with open(temp, 'rb') as f:
            os.fsync(f.fileno())
        os.replace(temp, path)
        return f'Removed {len(other)} non-VFQ French audio track(s) from {path.name}'
    finally:
        if os.path.exists(temp):
            os.unlink(temp)

def removevff(media, messages):
    changed = False
    seen = set()
    for version in media.media:
        for part in version.parts:
            if part.file in seen:
                continue
            seen.add(part.file)
            try:
                if detect_languages(part.file, messages):
                    changed = True
                result = remove_part(part.file) if REMOVE_VFF_ENABLED else None
                if result:
                    messages.append(result)
                    log.info(result)
                    changed = True
            except Exception as exc:
                log.exception('Audio processing failed for %s', part.file)
                messages.append(f'ERROR: Audio processing failed for {part.file}: {getattr(exc, "stderr", None) or exc}')
    if changed and not DRY_RUN:
        media.analyze()

def labeling(plex, messages):
    if not LABELING_ENABLED:
        log.info('Labeling disabled')
        return
    log.info('Starting Labeling')
    today = date.today()
    labeled = 0
    for kid in config['Kid']:
        name = kid['Name']
        ratings = csv(kid['ContentRating'])
        birthday = kid['BDay']
        age = today.year - birthday.year - ((today.month, today.day) < (birthday.month, birthday.day)) + kid['CommonSenseAgeOffset']
        languages = csv(kid['AudioLanguage'])
        excluded = csv(kid['Excluded_Labels']) + [name]
        conditions = [{'label!': label} for label in excluded]
        if languages:
            conditions.insert(0, {'or': [{'audioLanguage': language} for language in languages]})
        filters = {'and': conditions} if conditions else {}
        for library in LIBRARIES:
            log.info('Searching %s for %s with filters: %s', library, name, filters)
            try:
                medias = plex.library.section(library).search(filters=filters)
                log.info('Found %s candidate(s) in %s for %s', len(medias), library, name)
                for media in medias:
                    try:
                        eligible = getattr(media, 'contentRating', None) in ratings
                        if not eligible:
                            csm = getattr(media, 'commonSenseMedia', None)
                            ages = getattr(csm, 'ageRatings', None) or []
                            rating = getattr(ages[0], 'age', None) if ages else None
                            eligible = rating is not None and int(rating) <= age
                        if eligible:
                            if not DRY_RUN:
                                media.addLabel(name, locked=False)
                            msg = f'{"[DRY RUN] Would add" if DRY_RUN else "Added"} {name} label to {media.title} in {library}'
                            log.info(msg)
                            messages.append(msg)
                            labeled += 1
                    except Exception as exc:
                        log.exception('Labeling failed for %s', media.title)
                        messages.append(f'ERROR: Labeling {media.title}: {exc}')
            except Exception as exc:
                log.exception('Library search failed: %s', library)
                messages.append(f'ERROR: Library {library}: {exc}')
    log.info('Labeling completed: %s label(s)', labeled)

def notify(messages):
    if not messages:
        return
    # Re-read the notification settings before sending; fail closed.
    try:
        with CONFIG.open('rb') as f:
            settings = tomllib.load(f)['Pushover']
        if settings.get('Enabled') is not True:
            log.info('Pushover disabled; skipping notification')
            return
        key, token = settings.get('Key'), settings.get('Token')
        if not key or not token:
            log.warning('Pushover credentials missing; skipping notification')
            return
    except Exception:
        log.exception('Cannot read Pushover configuration; skipping notification')
        return
    # Pushover limits each message to 1024 characters.
    body = '\n'.join(messages)
    for offset in range(0, len(body), 1000):
        try:
            PushoverAPI(token).send_message(key, body[offset:offset+1000], title='MediaImport')
        except Exception:
            log.exception('Pushover notification failed')

def worker():
    while True:
        key = jobs.get()
        messages = []
        log.info('Worker starting job: %s', key)
        try:
            plex = PlexServer(PLEX_URL, PLEX_TOKEN, timeout=PLEX_TIMEOUT)
            if key != '__labeling__':
                media = plex.fetchItem(key)
                if media.type in ('movie', 'episode'):
                    try:
                        removevff(media, messages)
                    except Exception as exc:
                        log.exception('Media processing failed')
                        messages.append(f'ERROR: Media processing: {exc}')
            labeling(plex, messages)
        except Exception as exc:
            log.exception('Job failed: %s', key)
            messages.append(f'ERROR: Job {key}: {exc}')
        finally:
            notify(messages)
            with lock:
                pending.discard(key)
            jobs.task_done()

def enqueue(key):
    with lock:
        if key in pending:
            return 'duplicate', 200
        try:
            jobs.put_nowait(key)
        except queue.Full:
            return 'queue full', 503
        pending.add(key)
    return 'queued', 202

@app.route('/webhook/plex', methods=['GET', 'POST'])
def plex_webhook():
    if request.method == 'GET':
        return jsonify(status='ready', endpoint='/webhook/plex', version=VERSION), 200
    try:
        if 'payload' in request.form:
            data = json.loads(request.form['payload'])
        elif 'payload' in request.files:
            data = json.load(request.files['payload'].stream)
        else:
            data = request.get_json(silent=True)
            if data is None:
                data = json.loads(request.get_data())
        if not isinstance(data, dict):
            raise ValueError('Missing payload')
        event = data.get('event')
        metadata = data.get('Metadata') or {}
        if not isinstance(metadata, dict):
            raise ValueError('Invalid metadata')
        library = metadata.get('librarySectionTitle')
        if event != 'library.new':
            return jsonify(status='ignored', reason='event'), 200
        if not library and metadata.get('librarySectionID') is not None:
            plex = PlexServer(PLEX_URL, PLEX_TOKEN, timeout=WEBHOOK_TIMEOUT)
            library = plex.library.sectionByID(int(metadata['librarySectionID'])).title
        if library not in IMPORT_LIBRARIES:
            return jsonify(status='ignored', reason='library'), 200
        log.info('Plex event=%r library=%r type=%r title=%r key=%r ratingKey=%r',
                 event, library, metadata.get('type'), metadata.get('title'),
                 metadata.get('key'), metadata.get('ratingKey'))
        key = metadata.get('key')
        rating_key = str(metadata.get('ratingKey', ''))
        if rating_key.isascii() and rating_key.isdigit():
            key = '/library/metadata/' + rating_key
        elif isinstance(key, str):
            key = key.rstrip('/')
        if not isinstance(key, str) or not key.startswith('/library/metadata/') or not key.removeprefix('/library/metadata/').isdigit():
            raise ValueError('Invalid media key')
    except (ValueError, TypeError) as exc:
        log.warning('Invalid Plex webhook: %s', exc)
        return jsonify(error='Invalid webhook payload'), 400
    except Exception:
        log.exception('Webhook processing failed')
        return jsonify(error='Webhook processing failed'), 503
    status, code = enqueue(key)
    log.info('Webhook job %s: %s', key, status)
    return jsonify(status=status), 200 if code == 202 else code

@app.route('/labeling', methods=['POST'])
def manual_labeling():
    import hmac
    if not ADMIN_TOKEN or not hmac.compare_digest(request.headers.get('Authorization', ''), f'Bearer {ADMIN_TOKEN}'):
        return '', 403
    status, code = enqueue('__labeling__')
    return jsonify(status=status), code

@app.route('/health', methods=['GET'])
def health():
    return jsonify(status='ok' if processing_thread.is_alive() else 'error', queued=jobs.qsize(), dry_run=DRY_RUN, version=VERSION), 200 if processing_thread.is_alive() else 503

processing_thread = threading.Thread(target=worker, name='media-worker', daemon=True)
processing_thread.start()

if __name__ == '__main__':
    log.info('Configuration loaded from %s; dry-run=%s; RemoveVFF=%s; ULDAS=%s; labeling=%s', CONFIG, DRY_RUN, REMOVE_VFF_ENABLED, ULDAS_ENABLED, LABELING_ENABLED)
    log.info('Pushover enabled at startup: %s', PUSHOVER_ENABLED)
    log.info('VFQ detection strings: %s', VFQ_STRINGS)
    if not VFQ_STRINGS:
        log.warning('VFQ_STRINGS is empty; no audio tracks will be removed')
    log.info('MediaImport v%s listening on port %s; import libraries=%r', VERSION, FLASK_PORT, IMPORT_LIBRARIES)
    # Use Werkzeug directly to avoid Flask's stdout startup banner.
    from werkzeug.serving import run_simple
    run_simple(FLASK_HOST, FLASK_PORT, app, use_debugger=False, use_reloader=False, threaded=True)
