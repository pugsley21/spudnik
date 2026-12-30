"""Core logic for spudnik: find items, identify them with TMDb, rename and move them.

An "item" is one top-level entry in the input folder: a folder (usually a download)
or a single video file. Each item ends up either moved to the output folder, or
waiting for review in the web UI with the reason and the TMDb candidates found.
"""
import errno
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import unicodedata

import requests
from guessit import guessit

log = logging.getLogger("spudnik")

VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".m2ts", ".mpg", ".mpeg", ".iso"}
SUB_EXT = {".srt", ".sub", ".idx", ".ass", ".ssa", ".vtt", ".sup"}
JUNK_EXT = {".ignore", ".nfo", ".txt", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tbn", ".sfv", ".url",
            ".exe", ".md5", ".sha1", ".sha256", ".nzb", ".par2", ".srr", ".srs", ".lnk", ".html", ".htm",
            ".log", ".diz", ".torrent", ".db", ".ini"}
JUNK_NAMES = {"thumbs.db", "desktop.ini", ".ds_store"}


def is_junk(path, min_bytes):
    """Files that are safe to delete once the movie itself has been moved."""
    base = os.path.basename(path).lower()
    ext = os.path.splitext(base)[1]
    if base in JUNK_NAMES or base.startswith("._"):      # Windows/Mac system files
        return True
    if ext in VIDEO_EXT:                                  # samples and other small videos
        return os.path.getsize(path) < min_bytes
    return ext in JUNK_EXT or ext in SUB_EXT
SKIP_PREFIXES = ("_UNPACK_", "_FAILED_", ".", "@eaDir", "#recycle")
PART_RE = re.compile(r"(?:^|[\s._\-\[(])(?:cd|disc|disk|part|pt)[\s._\-]*([1-9])(?:$|[\s._\-\])])", re.I)
ILLEGAL = re.compile(r'[\\/*?"<>|]')
IMDB_RE = re.compile(r"\b(tt\d{7,9})\b")


def _num(lo, hi, cast=float):
    def parse(v, cfg):
        try:
            n = cast(str(v).strip())
        except ValueError:
            raise ValueError("must be a number") from None
        if not lo <= n <= hi:
            raise ValueError(f"must be between {lo} and {hi}")
        return n
    return parse


def _bool(v, cfg):
    return v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")


def _folder(v, cfg):
    p = str(v).strip()
    if not p.startswith("/"):
        raise ValueError("must be a full path such as /media/movies_temp")
    real = os.path.realpath(p)
    root = getattr(cfg, "media_root", None)
    if root and real != root and not real.startswith(root + os.sep):
        raise ValueError(f"must be inside {root} (the folder mounted into the container)")
    if not os.path.isdir(real):
        raise ValueError(f"{p} does not exist inside the container")
    if not os.access(real, os.W_OK):
        raise ValueError(f"{p} is not writable by the container user")
    return real


def _choice(*opts):
    def parse(v, cfg):
        v = str(v).strip().lower()
        if v not in opts:
            raise ValueError("must be one of " + ", ".join(opts))
        return v
    return parse


def _lang(v, cfg):
    v = str(v).strip()
    if not re.fullmatch(r"[a-z]{2}(-[A-Z]{2})?", v):
        raise ValueError("use a code like en-US or en-AU")
    return v


def _urls(v, cfg):
    items = v if isinstance(v, list) else re.split(r"[\s,]+", str(v))
    return [u.strip() for u in items if u.strip()]


LANGUAGES = {
    "en-AU": "English (Australia)", "en-US": "English (US)", "en-GB": "English (UK)", "en-NZ": "English (New Zealand)",
    "en-CA": "English (Canada)", "fr-FR": "French", "fr-CA": "French (Canada)", "de-DE": "German",
    "es-ES": "Spanish (Spain)", "es-MX": "Spanish (Mexico)", "it-IT": "Italian", "pt-PT": "Portuguese",
    "pt-BR": "Portuguese (Brazil)", "nl-NL": "Dutch", "sv-SE": "Swedish", "da-DK": "Danish", "no-NO": "Norwegian",
    "fi-FI": "Finnish", "pl-PL": "Polish", "cs-CZ": "Czech", "hu-HU": "Hungarian", "el-GR": "Greek",
    "tr-TR": "Turkish", "ru-RU": "Russian", "uk-UA": "Ukrainian", "he-IL": "Hebrew", "ar-SA": "Arabic",
    "hi-IN": "Hindi", "th-TH": "Thai", "vi-VN": "Vietnamese", "id-ID": "Indonesian", "ms-MY": "Malay",
    "zh-CN": "Chinese (Simplified)", "zh-TW": "Chinese (Traditional)", "zh-HK": "Chinese (Hong Kong)",
    "ja-JP": "Japanese", "ko-KR": "Korean",
}


FIELDS = {
    "input_dir":        {"label": "Input folder", "kind": "folder", "parse": _folder,
                         "help": "Where finished downloads land (watched for new movies)"},
    "output_dir":       {"label": "Output folder", "kind": "folder", "parse": _folder,
                         "help": "Where renamed movies are moved to"},
    "scan_minutes":     {"label": "Scan every (minutes)", "kind": "number", "parse": _num(1, 1440),
                         "help": "How often the input folder is checked"},
    "settle_minutes":   {"label": "Settle time (minutes)", "kind": "number", "parse": _num(0, 1440),
                         "help": "Leave a release alone until nothing in it has changed for this long"},
    "min_video_mb":     {"label": "Minimum video size (MB)", "kind": "number", "parse": _num(1, 100000, int),
                         "help": "Smaller videos are treated as samples"},
    "year_tolerance":   {"label": "Year tolerance", "kind": "number", "parse": _num(0, 3, int),
                         "help": "How far the release year may be from TMDb's year"},
    "language":         {"label": "TMDb language", "kind": "choice", "parse": _lang, "options": LANGUAGES,
                         "help": "Language TMDb uses for movie titles"},
    "colon":            {"label": "Colons in titles", "kind": "choice", "parse": _choice("delete", "dash"),
                         "options": {"delete": "Remove them", "dash": "Replace with ' -'"}},
    "delete_leftovers": {"label": "Delete leftover junk", "kind": "bool", "parse": _bool,
                         "help": "Remove nfo, images, par2, nzb, samples and so on after a move"},
    "marker_files":     {"label": "Write reason files", "kind": "bool", "parse": _bool,
                         "help": "Write <name>.spudnik.ignore next to anything it could not rename"},
    "apprise_urls":     {"label": "Notifications (Apprise URLs)", "kind": "urls", "parse": _urls,
                         "help": "One per line, e.g. tgram://..., discord://..., mailto://... Leave empty for none"},
    "dry_run":          {"label": "Dry run", "kind": "bool", "parse": _bool},
}
ENV_VARS = {"input_dir": "INPUT_DIR", "output_dir": "OUTPUT_DIR", "scan_minutes": "SCAN_MINUTES",
            "settle_minutes": "SETTLE_MINUTES", "min_video_mb": "MIN_VIDEO_MB", "year_tolerance": "YEAR_TOLERANCE",
            "language": "TMDB_LANGUAGE", "colon": "COLON_REPLACEMENT", "delete_leftovers": "DELETE_LEFTOVERS",
            "marker_files": "MARKER_FILES", "apprise_urls": "APPRISE_URLS", "dry_run": "DRY_RUN"}


class Config:
    def __init__(self):
        e = os.environ.get
        self.input_dir = e("INPUT_DIR", "/input")
        self.output_dir = e("OUTPUT_DIR", "/output")
        self.config_dir = e("CONFIG_DIR", "/config")
        self.scan_minutes = float(e("SCAN_MINUTES", "10"))
        self.settle_minutes = float(e("SETTLE_MINUTES", "10"))
        self.min_video_mb = int(e("MIN_VIDEO_MB", "200"))
        self.year_tolerance = int(e("YEAR_TOLERANCE", "1"))
        self.language = e("TMDB_LANGUAGE", "en-US")
        self.dry_run = e("DRY_RUN", "true").lower() in ("1", "true", "yes")
        self.delete_leftovers = e("DELETE_LEFTOVERS", "true").lower() in ("1", "true", "yes")
        self.apprise_urls = [u for u in re.split(r"[\s,]+", e("APPRISE_URLS", "")) if u]
        self.colon = e("COLON_REPLACEMENT", "delete").lower()   # delete | dash
        self.marker_files = e("MARKER_FILES", "true").lower() in ("1", "true", "yes")
        self.key_file = e("TMDB_API_KEY_FILE", os.path.join(self.config_dir, "tmdb_api_key"))
        key = e("TMDB_API_KEY", "")
        if not key and os.path.isfile(self.key_file):
            key = open(self.key_file, encoding="utf-8").read().strip()
        self.tmdb_key = key
        self.media_root = os.path.realpath(e("MEDIA_ROOT", "/media"))
        self.media_root_host = e("MEDIA_ROOT_HOST", "").strip()   # display only: where MEDIA_ROOT lives on the host
        self.settings_file = os.path.join(self.config_dir, "settings.json")
        self.env_values = {f: getattr(self, f) for f in FIELDS}   # compose file value, or built-in default
        self.env_set = {f for f, var in ENV_VARS.items() if os.environ.get(var, "").strip()}
        self.source = {f: "default" for f in FIELDS}
        try:
            ui = json.load(open(self.settings_file, encoding="utf-8"))
        except (OSError, ValueError):
            ui = {}
        for f, v in ui.items():   # settings saved in the web UI win over the compose file
            if f in FIELDS:
                try:
                    setattr(self, f, FIELDS[f]["parse"](v, self))
                    self.source[f] = "web UI"
                except ValueError as err:
                    log.warning("ignoring saved setting %s=%r: %s", f, v, err)

    @property
    def dry_run_source(self):
        return self.source["dry_run"]

    def _write_settings(self, data):
        tmp = self.settings_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, self.settings_file)

    def _read_settings(self):
        try:
            return json.load(open(self.settings_file, encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save_setting(self, name, value):
        data = self._read_settings()
        data[name] = value
        self._write_settings(data)
        self.source[name] = "web UI"

    def update(self, form):
        """Validate every field from the settings form first, then apply and save them all.
        Returns a list of problems; nothing is changed if there are any."""
        new, errors = {}, []
        for f, spec in FIELDS.items():
            if f == "dry_run":
                continue
            raw = form.get(f, "") if spec["kind"] != "bool" else (form.get(f) == "on")
            try:
                new[f] = spec["parse"](raw, self)
            except ValueError as err:
                errors.append(f"{spec['label']}: {err}")
        if not errors:
            i, o = new["input_dir"], new["output_dir"]
            if i == o or o.startswith(i + os.sep) or i.startswith(o + os.sep):
                errors.append("Input and output folders must be separate (and not inside each other)")
        if errors:
            return errors
        data = self._read_settings()
        for f, v in new.items():
            if v != getattr(self, f) or f in data:
                setattr(self, f, v)
                data[f] = v
                self.source[f] = "web UI"
        self._write_settings(data)
        return []

    def default_from(self, f):
        return "compose file" if f in self.env_set else "built-in default"

    def reset(self):
        """Forget web UI changes (except dry run) and go back to the defaults: the compose file
        value where one is set, otherwise the built-in default. A default folder that does not
        exist is skipped so scanning keeps working. Returns notes about anything kept."""
        data = {k: v for k, v in self._read_settings().items() if k == "dry_run"}
        kept = []
        for f, v in self.env_values.items():
            if f == "dry_run":
                continue
            if FIELDS[f]["kind"] == "folder" and not os.path.isdir(v):
                kept.append(f"{FIELDS[f]['label']} kept as {getattr(self, f)}: the default {v} does not exist")
                data[f] = getattr(self, f)
                continue
            setattr(self, f, v)
            self.source[f] = "default"
        self._write_settings(data)
        return kept

    def save_key(self, key):
        """Store the TMDb key in the config folder (owner-only) and use it from now on."""
        tmp = self.key_file + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key.strip() + "\n")
        os.replace(tmp, self.key_file)
        self.tmdb_key = key.strip()

    def key_hint(self):
        return f"set (ends ...{self.tmdb_key[-4:]})" if len(self.tmdb_key) > 8 else ("set" if self.tmdb_key else "MISSING")

    def summary(self):
        return {
            "Input": self.input_dir, "Output": self.output_dir,
            "Scan every": f"{self.scan_minutes:g} min", "Settle time": f"{self.settle_minutes:g} min",
            "Min video size": f"{self.min_video_mb} MB", "Year tolerance": f"+/- {self.year_tolerance}",
            "TMDb language": self.language, "TMDb key": self.key_hint(),
            "Dry run": ("yes" if self.dry_run else "no") + f" ({'set in the web UI' if self.dry_run_source == 'web UI' else 'from the ' + self.default_from('dry_run')})",
            "Delete leftovers": "yes" if self.delete_leftovers else "no",
            "Reason files": "written (<name>.spudnik.ignore)" if self.marker_files else "off",
            "Colons": "removed" if self.colon == "delete" else "replaced with ' -'",
            "Notifications": f"{len(self.apprise_urls)} target(s)" if self.apprise_urls else "off",
        }


# ----------------------------------------------------------------- naming

def title_the(title):
    """Radarr/Sonarr 'TitleThe': move a leading 'The' to the end."""
    m = re.match(r"^the\s+(.+)$", title.strip(), re.I)
    return f"{m.group(1)}, {title.strip()[:3]}" if m else title.strip()


COLON_MODE = os.environ.get("COLON_REPLACEMENT", "delete").lower()


def clean_name(s):
    s = s.replace(":", " -") if COLON_MODE == "dash" else s.replace(":", "")
    s = ILLEGAL.sub("", s)
    s = re.sub(r"\s+", " ", s).strip().rstrip(".")
    return s


def movie_name(title, year):
    return clean_name(f"{title_the(title)} ({year})" if year else title_the(title))


NUMBER_WORDS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7",
                "eight": "8", "nine": "9", "ten": "10", "i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5"}


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    s = re.sub(r"^(the|a|an) ", "", s)
    s = re.sub(r"\bpart (\w+)\b", lambda m: "part " + NUMBER_WORDS.get(m.group(1), m.group(1)), s)
    return s


def key(s):
    """Comparison key: like norm, but spacing and hyphens do not matter (WALL-E == WALL·E)."""
    return norm(s).replace(" ", "")


# ----------------------------------------------------------------- TMDb

class TMDb:
    BASE = "https://api.themoviedb.org/3"

    def __init__(self, key, language):
        self.key, self.language = key, language
        self.s = requests.Session()

    def _get(self, path, **params):
        if not self.key:
            raise RuntimeError("TMDb API key is not set")
        headers = {"Accept": "application/json"}
        if self.key.startswith("eyJ"):          # v4 read access token
            headers["Authorization"] = "Bearer " + self.key
        else:
            params["api_key"] = self.key
        params.setdefault("language", self.language)
        r = self.s.get(self.BASE + path, params=params, headers=headers, timeout=20)
        r.raise_for_status()
        return r.json()

    def search(self, query, year=None):
        params = {"query": query, "include_adult": "false"}
        if year:
            params["year"] = year
        res = self._get("/search/movie", **params).get("results", [])
        if year and not res:                      # year can be off by one on TMDb
            res = self._get("/search/movie", query=query, include_adult="false").get("results", [])
        return [simplify(m) for m in res[:15]]

    def movie(self, tmdb_id):
        return simplify(self._get(f"/movie/{int(tmdb_id)}"))

    def test(self):
        """One cheap call to prove the key works."""
        self._get("/configuration")
        return True

    def find_imdb(self, imdb_id):
        """Exact lookup by IMDb ID (tt1234567) through TMDb's find endpoint."""
        res = self._get(f"/find/{imdb_id}", external_source="imdb_id").get("movie_results", [])
        return simplify(res[0]) if res else None


def simplify(m):
    date = m.get("release_date") or ""
    return {"id": m.get("id"), "title": m.get("title") or "", "original_title": m.get("original_title") or "",
            "year": int(date[:4]) if date[:4].isdigit() else None,
            "overview": (m.get("overview") or "")[:300], "poster": m.get("poster_path")}


def pick(guess_titles, guess_year, candidates, tolerance):
    """Return (movie, reason). movie is None when it is not clear-cut.

    guess_titles is a list of readings of the name; a candidate qualifies only if its
    title (or original title) is the same as one of them, ignoring case, punctuation,
    spacing and a leading The/A/An. Similar-but-different titles never qualify.
    """
    if isinstance(guess_titles, str):
        guess_titles = [guess_titles]
    if not guess_year:
        return None, "no year in the name"
    wanted = {key(t) for t in guess_titles if key(t)}
    same = [c for c in candidates if wanted & {key(c["title"]), key(c["original_title"])}]
    if not same:
        return None, "no TMDb title matches the name"
    exact = [c for c in same if c["year"] == guess_year]
    if len(exact) == 1:
        return exact[0], "title and year match"
    if len(exact) > 1:
        return None, f"{len(exact)} movies called that in {guess_year}"
    near = [c for c in same if c["year"] and abs(c["year"] - guess_year) <= tolerance]
    if len(near) == 1:
        return near[0], f"title matches, year {near[0]['year']} within {tolerance} of {guess_year}"
    if len(near) > 1:
        return None, "several movies called that within the year tolerance"
    return None, f"title matches but no year near {guess_year}"


# ----------------------------------------------------------------- store

class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        with self._db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY, name TEXT UNIQUE, status TEXT, reason TEXT,
                guess TEXT, candidates TEXT, updated REAL);
            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY, ts REAL, source TEXT, dest TEXT, tmdb_id INTEGER,
                title TEXT, year INTEGER, how TEXT, note TEXT);
            CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
            """)

    def _db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def q(self, sql, args=(), one=False):
        with self.lock, self._db() as db:
            cur = db.execute(sql, args)
            rows = cur.fetchall()
            return (rows[0] if rows else None) if one else rows

    def set_item(self, name, status, reason, guess=None, candidates=None):
        self.q("""INSERT INTO items(name,status,reason,guess,candidates,updated) VALUES(?,?,?,?,?,?)
                  ON CONFLICT(name) DO UPDATE SET status=excluded.status, reason=excluded.reason,
                  guess=COALESCE(excluded.guess, items.guess),
                  candidates=COALESCE(excluded.candidates, items.candidates), updated=excluded.updated""",
               (name, status, reason, json.dumps(guess) if guess is not None else None,
                json.dumps(candidates) if candidates is not None else None, time.time()))

    def release_plans(self):
        """Dry run switched off: carry out exactly what the dry run decided (including your
        manual picks) instead of deciding again. Old plans without a saved decision are retried."""
        self.q("UPDATE items SET status='queued', reason='from the dry run; moving shortly', updated=? "
               "WHERE status='planned' AND guess LIKE '%\"chosen\"%'", (time.time(),))
        self.q("DELETE FROM items WHERE status='planned'")

    def meta(self, k, v=None):
        if v is None:
            r = self.q("SELECT v FROM meta WHERE k=?", (k,), one=True)
            return r["v"] if r else None
        self.q("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


# ----------------------------------------------------------------- files

def walk_files(path):
    if os.path.isfile(path):
        return [path]
    out = []
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        out += [os.path.join(root, f) for f in files]
    return out


def newest_mtime(path):
    ts = [os.path.getmtime(f) for f in walk_files(path)] or [os.path.getmtime(path)]
    return max(ts)


def is_sample(path, size, min_bytes):
    return "sample" in os.path.basename(path).lower() and size < min_bytes * 3


LANG_NAMES = {
    "english": "en", "eng": "en", "french": "fr", "fre": "fr", "fra": "fr", "german": "de", "ger": "de", "deu": "de",
    "spanish": "es", "spa": "es", "castilian": "es", "latin american": "es-419", "italian": "it", "ita": "it",
    "portuguese": "pt", "por": "pt", "brazilian": "pt-BR", "dutch": "nl", "dut": "nl", "nld": "nl",
    "swedish": "sv", "swe": "sv", "norwegian": "no", "nor": "no", "danish": "da", "dan": "da", "finnish": "fi",
    "fin": "fi", "polish": "pl", "pol": "pl", "russian": "ru", "rus": "ru", "czech": "cs", "cze": "cs",
    "hungarian": "hu", "hun": "hu", "greek": "el", "gre": "el", "turkish": "tr", "tur": "tr", "arabic": "ar",
    "ara": "ar", "hebrew": "he", "heb": "he", "hindi": "hi-IN", "chinese": "zh", "chi": "zh", "zho": "zh",
    "japanese": "ja", "jpn": "ja", "korean": "ko", "kor": "ko", "thai": "th", "vietnamese": "vi",
    "indonesian": "id", "malay": "ms", "romanian": "ro", "rum": "ro", "bulgarian": "bg", "croatian": "hr",
    "serbian": "sr", "slovenian": "sl", "slovak": "sk", "ukrainian": "uk", "ukr": "uk",
}
FLAG_TAGS = {"forced": "forced", "sdh": "sdh", "cc": "cc", "hi": "sdh", "hearing impaired": "sdh"}


def sub_suffix(sub_path, video_stem):
    """Language/forced/SDH tags from a subtitle name or its Subs folder name,
    e.g. 'movie.eng.forced.srt' -> '.en.forced', 'Subs/2_English.srt' -> '.en'."""
    stem = os.path.splitext(os.path.basename(sub_path))[0]
    if stem.lower().startswith(video_stem.lower()):
        stem = stem[len(video_stem):]
    text = " ".join(t for t in re.split(r"[._\s\-\[\]()]+", stem) if t).lower()
    # a Subs/<Movie name>/ folder can hold just '2_English.srt' style names; fall back to the folder name
    if not text.strip() and os.path.basename(os.path.dirname(sub_path)).lower() not in ("subs", "subtitles"):
        text = os.path.basename(os.path.dirname(sub_path)).lower()
    lang, flags = None, []
    for phrase, code in sorted(LANG_NAMES.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"(?<![a-z]){re.escape(phrase)}(?![a-z])", text):
            lang = code
            break
    if not lang:
        for t in text.split():
            if re.fullmatch(r"[a-z]{2}", t) and t not in FLAG_TAGS:
                lang = t
                break
    for phrase, flag in FLAG_TAGS.items():
        if re.search(rf"(?<![a-z]){re.escape(phrase)}(?![a-z])", text) and flag not in flags:
            flags.append(flag)
    return "".join("." + t for t in ([lang] if lang else []) + flags)


def fast_copy(src, dst):
    """Copy a file, letting the filesystem do it where it can. On SMB/CIFS mounts of the same
    server, copy_file_range becomes a server-side copy, so the data never crosses the network.
    Falls back to an ordinary copy. Returns "server" or "normal"."""
    if hasattr(os, "copy_file_range"):
        size = os.path.getsize(src)
        fin = os.open(src, os.O_RDONLY)
        try:
            fout = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            try:
                done = 0
                while done < size:
                    n = os.copy_file_range(fin, fout, min(size - done, 1 << 30))
                    if n == 0:
                        break
                    done += n
                if done == size:
                    return "server"
            except OSError as e:
                if e.errno not in (errno.EXDEV, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
                    raise
            finally:
                os.close(fout)
        finally:
            os.close(fin)
    shutil.copyfile(src, dst)
    return "normal"


class Sorter:
    def __init__(self, cfg):
        self.cfg = cfg
        os.makedirs(cfg.config_dir, exist_ok=True)
        self.store = Store(os.path.join(cfg.config_dir, "spudnik.db"))
        self.tmdb = TMDb(cfg.tmdb_key, cfg.language)
        self.run_lock = threading.Lock()
        self._warned_copy = False
        self._copy_method = None
        self.wake = threading.Event()
        if not cfg.dry_run:   # dry run switched off: process what it only planned before
            self.store.release_plans()

    def set_dry_run(self, on):
        self.cfg.dry_run = on
        self.cfg.save_setting("dry_run", on)
        if not on:   # process for real what was only planned before
            self.store.release_plans()
        log.info("dry run turned %s in the web UI", "on" if on else "off")

    # ---- reason ("ignore") files, CouchPotato style

    def marker_path(self, name):
        p = os.path.join(self.cfg.input_dir, name)
        folder = p if os.path.isdir(p) else self.cfg.input_dir
        return os.path.join(folder, f"{name}.spudnik.ignore")

    def write_marker(self, name, status, reason, guess=None, candidates=None):
        if not self.cfg.marker_files or self.cfg.dry_run:
            return
        lines = ["This file is from Spudnik.",
                 f"It could not rename this release automatically ({status}).", "",
                 f"Reason: {reason}"]
        if guess and guess.get("title"):
            lines.append(f"Read the name as: {guess['title']}" + (f" ({guess['year']})" if guess.get("year") else ""))
        if candidates:
            lines.append("Closest TMDb matches:")
            lines += [f"  - {c['title']} ({c.get('year') or '?'})  https://www.themoviedb.org/movie/{c['id']}"
                      for c in candidates[:5]]
        lines += ["", "Pick the right movie in the Spudnik web UI, or fix the folder name and",
                  "delete this file: Spudnik then tries again on its next scan.",
                  "", time.strftime("Written %d %b %Y %H:%M")]
        try:
            with open(self.marker_path(name), "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
        except OSError as e:
            log.warning("could not write reason file for %s: %s", name, e)

    def remove_marker(self, name):
        try:
            os.remove(self.marker_path(name))
        except OSError:
            pass

    def review(self, name, reason, guess=None, candidates=None):
        self.store.set_item(name, "review", reason, guess, candidates)
        self.write_marker(name, "needs review", reason, guess, candidates)

    # ---- discovery

    def entries(self):
        try:
            names = sorted(os.listdir(self.cfg.input_dir))
        except OSError as e:
            log.error("cannot read input folder: %s", e)
            return []
        out = []
        for n in names:
            if n.startswith(SKIP_PREFIXES):
                continue
            p = os.path.join(self.cfg.input_dir, n)
            if os.path.isdir(p) or os.path.splitext(n)[1].lower() in VIDEO_EXT:
                out.append(n)
        return out

    def settled(self, path):
        files = [f for f in walk_files(path) if not f.endswith(".spudnik.ignore")]
        if any(f.endswith((".!qB", ".part", ".tmp")) for f in files):
            return False
        newest = max([os.path.getmtime(f) for f in files] or [os.path.getmtime(path)])
        return time.time() - newest >= self.cfg.settle_minutes * 60

    # ---- identification

    def guess(self, name):
        g = guessit(name)
        title = str(g.get("title") or os.path.splitext(name)[0])
        year = g.get("year")
        if isinstance(year, list):
            year = year[0]
        year = int(year) if year else None
        titles = [title]
        part = g.get("part")
        if part and not isinstance(part, list):
            titles.insert(0, f"{title} Part {part}")      # "Part One/2" is part of the title
        # The raw text before the year, in case the parser split something it should not
        # have (it reads "WALL-E" as just "E").
        stem = os.path.splitext(name)[0] if os.path.splitext(name)[1].lower() in VIDEO_EXT else name
        if year:
            m = re.match(rf"^(.+?)[\s._\-(\[]+{year}(?:[\s._\-)\]]|$)", stem)
            if m:
                raw = re.sub(r"(?<=\w)[._](?=\w)", " ", m.group(1)).strip(" ._-")
                if raw and key(raw) not in {key(t) for t in titles}:
                    titles.append(raw)
        longest = max(len(key(t)) for t in titles)
        if longest >= 4:
            titles = [t for t in titles if len(key(t)) >= 3]
        return {"title": titles[0], "titles": titles, "year": year}

    def imdb_id(self, name):
        m = IMDB_RE.search(name)
        if m:
            return m.group(1)
        path = os.path.join(self.cfg.input_dir, name)
        for f in walk_files(path):
            if os.path.splitext(f)[1].lower() in (".nfo", ".txt") and os.path.getsize(f) < 512 * 1024:
                try:
                    m = IMDB_RE.search(open(f, encoding="utf-8", errors="ignore").read())
                except OSError:
                    continue
                if m:
                    return m.group(1)
        return None

    # ---- planning

    def plan(self, name, movie):
        """Return (moves, dest_dir, leftovers) or raise ValueError(reason)."""
        src = os.path.join(self.cfg.input_dir, name)
        min_bytes = self.cfg.min_video_mb * 1024 * 1024
        files = walk_files(src)
        videos = []
        for f in files:
            if os.path.splitext(f)[1].lower() in VIDEO_EXT:
                size = os.path.getsize(f)
                if size >= min_bytes and not is_sample(f, size, min_bytes):
                    videos.append(f)
        if not videos:
            raise ValueError(f"no video file of {self.cfg.min_video_mb} MB or more")
        base = movie_name(movie["title"], movie["year"])
        dest_dir = os.path.join(self.cfg.output_dir, base)
        moves = []
        if len(videos) == 1:
            v = videos[0]
            moves.append((v, base + os.path.splitext(v)[1].lower()))
            stems = {os.path.splitext(os.path.basename(v))[0]: base}
        else:
            parts = {}
            for v in videos:
                m = PART_RE.search(os.path.splitext(os.path.basename(v))[0])
                if not m:
                    raise ValueError(f"{len(videos)} video files and they are not numbered parts")
                parts.setdefault(int(m.group(1)), []).append(v)
            if any(len(x) > 1 for x in parts.values()):
                raise ValueError("two video files claim the same part number")
            stems = {}
            for n, (v,) in sorted(parts.items()):
                moves.append((v, f"{base} - cd{n}{os.path.splitext(v)[1].lower()}"))
                stems[os.path.splitext(os.path.basename(v))[0]] = f"{base} - cd{n}"
        used = {d.lower() for _, d in moves}
        main_stem = next(iter(stems))
        # group by source path without extension, so .idx/.sub pairs always get the same new name
        groups = {}
        for f in files:
            if os.path.splitext(f)[1].lower() in SUB_EXT:
                groups.setdefault(os.path.splitext(f)[0], []).append(f)
        for src_stem, members in sorted(groups.items()):
            fstem = os.path.basename(src_stem)
            owner = next((s for s in stems if fstem.lower().startswith(s.lower())), main_stem)
            target_base = (stems[owner] if len(stems) > 1 else base) + sub_suffix(members[0], owner)
            exts = [os.path.splitext(m)[1].lower() for m in members]
            name, i = target_base, 2
            while any((name + e).lower() in used for e in exts):
                name, i = f"{target_base}.{i}", i + 1
            for m, e in zip(members, exts):
                used.add((name + e).lower())
                moves.append((m, name + e))
        moved = {s for s, _ in moves}
        leftovers = [f for f in files if f not in moved]
        return moves, dest_dir, leftovers

    # ---- execution

    def execute(self, name, movie, how):
        moves, dest_dir, leftovers = self.plan(name, movie)
        if os.path.exists(dest_dir) and os.listdir(dest_dir):
            raise ValueError(f"'{os.path.basename(dest_dir)}' already exists in the output folder")
        src = os.path.join(self.cfg.input_dir, name)
        if self.cfg.dry_run:
            note = "DRY RUN: " + "; ".join(f"{os.path.basename(s)} -> {d}" for s, d in moves)
            log.info("%s", note)
            self.store.q("INSERT INTO history(ts,source,dest,tmdb_id,title,year,how,note) VALUES(?,?,?,?,?,?,?,?)",
                         (time.time(), name, dest_dir, movie["id"], movie["title"], movie["year"], how, note))
            row = self.store.q("SELECT guess FROM items WHERE name=?", (name,), one=True)
            guess = json.loads(row["guess"]) if row and row["guess"] else {}
            guess["chosen"] = {"id": movie["id"], "title": movie["title"], "year": movie.get("year"), "how": how}
            self.store.set_item(name, "planned", "dry run: would be moved (see history)", guess)
            return dest_dir
        staging_root = os.path.join(self.cfg.output_dir, ".spudnik-staging")
        staging = os.path.join(staging_root, os.path.basename(dest_dir))
        if os.path.exists(staging):
            shutil.rmtree(staging)
        os.makedirs(staging)
        renamed, copied = [], []
        try:
            for s, d in moves:
                target = os.path.join(staging, d)
                try:
                    os.rename(s, target)      # same filesystem: instant, no data copied
                    renamed.append((s, target))
                    continue
                except OSError as e:
                    if e.errno != errno.EXDEV:
                        raise
                how = fast_copy(s, target)    # different filesystems: copy, check, delete later
                if how != self._copy_method:
                    self._copy_method = how
                    log.info("copying with %s", "server-side copy (copy_file_range)" if how == "server" else "a normal copy")
                if os.path.getsize(target) != os.path.getsize(s):
                    raise IOError(f"size check failed copying {os.path.basename(s)}")
                try:
                    shutil.copystat(s, target)
                except OSError:
                    pass
                copied.append(s)
            if os.path.exists(dest_dir):      # empty folder left behind earlier
                os.rmdir(dest_dir)
            os.rename(staging, dest_dir)
        except Exception:
            for s, target in reversed(renamed):   # put renamed files back where they were
                try:
                    os.rename(target, s)
                except OSError:
                    log.error("could not return %s to %s", target, s)
            shutil.rmtree(staging, ignore_errors=True)
            raise
        try:
            os.rmdir(staging_root)            # tidy up the staging folder when empty
        except OSError:
            pass
        for s in copied:
            os.remove(s)
        if copied and not self._warned_copy:
            self._warned_copy = True
            log.warning("input and output are on different filesystems inside the container, so files "
                        "are copied instead of renamed; mount one share that holds both to make moves instant")
        if not os.path.isdir(src):
            self.remove_marker(name)
        note = ""
        if os.path.isdir(src):
            rest = walk_files(src)
            min_bytes = self.cfg.min_video_mb * 1024 * 1024
            keep = [f for f in rest if not is_junk(f, min_bytes)]
            if not rest or (not keep and self.cfg.delete_leftovers):
                shutil.rmtree(src)
            else:
                shown = ", ".join(os.path.basename(f) for f in keep[:3]) + ("..." if len(keep) > 3 else "")
                note = f"left the source folder because of {len(keep)} unrecognised file(s): {shown}"
        self.record(name, dest_dir, movie, how, note)
        log.info("moved %s -> %s", name, dest_dir)
        return dest_dir

    def record(self, name, dest, movie, how, note):
        self.store.q("INSERT INTO history(ts,source,dest,tmdb_id,title,year,how,note) VALUES(?,?,?,?,?,?,?,?)",
                     (time.time(), name, dest, movie["id"], movie["title"], movie["year"], how, note))
        self.store.q("DELETE FROM items WHERE name=?", (name,))

    # ---- scanning

    def scan(self):
        with self.run_lock:
            report = {"moved": [], "review": [], "errors": []}
            present = set(self.entries())
            for row in self.store.q("SELECT name FROM items"):
                if row["name"] not in present:
                    self.store.q("DELETE FROM items WHERE name=?", (row["name"],))
            self.process_queued(report)
            for name in sorted(present):
                self.process_queued(report)      # picks made while this scan is running go next
                if not os.path.lexists(os.path.join(self.cfg.input_dir, name)):
                    continue                     # just moved by a queued pick
                row = self.store.q("SELECT status FROM items WHERE name=?", (name,), one=True)
                has_marker = os.path.exists(self.marker_path(name))
                if row and row["status"] in ("review", "ignored") and self.cfg.marker_files \
                        and not self.cfg.dry_run and not has_marker:
                    # reason file deleted by hand: try this one again
                    self.store.q("DELETE FROM items WHERE name=?", (name,))
                    row = None
                if row and row["status"] in ("review", "ignored", "planned", "queued"):
                    continue
                if has_marker and not row:
                    # reason file from an earlier run (database reset): keep it on hold
                    reason = "on hold: a .spudnik.ignore file is present (delete it to retry)"
                    self.store.set_item(name, "review", reason)
                    continue
                path = os.path.join(self.cfg.input_dir, name)
                try:
                    if not self.settled(path):
                        continue
                    g = self.guess(name)
                    imdb = self.imdb_id(name)
                    if imdb:
                        movie = self.tmdb.find_imdb(imdb)
                        if movie and movie.get("year"):
                            dest = self.execute(name, movie, f"auto (IMDb ID {imdb})")
                            report["moved"].append(f"{name} -> {os.path.basename(dest)}")
                            continue
                    cands, seen = [], set()
                    for t in g["titles"][:3]:
                        for c in self.tmdb.search(t, g["year"]):
                            if c["id"] not in seen:
                                seen.add(c["id"])
                                cands.append(c)
                    movie, why = pick(g["titles"], g["year"], cands, self.cfg.year_tolerance)
                    if not movie:
                        self.review(name, why, g, cands)
                        report["review"].append(f"{name}: {why}")
                        continue
                    dest = self.execute(name, movie, f"auto ({why})")
                    report["moved"].append(f"{name} -> {os.path.basename(dest)}")
                except ValueError as e:
                    self.review(name, str(e))
                    report["review"].append(f"{name}: {e}")
                except Exception as e:  # noqa: BLE001 - keep scanning the rest
                    log.exception("error processing %s", name)
                    self.review(name, f"error: {e}")
                    report["errors"].append(f"{name}: {e}")
            self.process_queued(report)
            self.store.meta("last_scan", time.time())
            self.notify(report)
            return report

    def choose(self, item_id, tmdb_id):
        """Queue a manual pick and return at once. The scan thread does the move (copying can
        take minutes), so the web page never waits on a scan or a copy."""
        row = self.store.q("SELECT name, guess FROM items WHERE id=?", (item_id,), one=True)
        if not row:
            raise ValueError("item not found")
        movie = self.tmdb.movie(tmdb_id)          # quick lookup, so a bad ID fails here
        guess = json.loads(row["guess"]) if row["guess"] else {}
        guess["chosen"] = {"id": movie["id"], "title": movie["title"], "year": movie.get("year"), "how": "manual"}
        label = f"{movie['title']} ({movie.get('year') or '?'})"
        self.store.set_item(row["name"], "queued", f"you picked {label}; moving shortly", guess)
        self.remove_marker(row["name"])
        self.wake.set()
        return label

    def process_queued(self, report):
        """Move releases you picked in the web UI. Called by the scan, before and between items."""
        for row in self.store.q("SELECT name, guess FROM items WHERE status='queued' ORDER BY updated"):
            chosen = (json.loads(row["guess"]) if row["guess"] else {}).get("chosen") or {}
            name = row["name"]
            try:
                movie = self.tmdb.movie(chosen["id"])
                dest = self.execute(name, movie, chosen.get("how") or "manual")
                report["moved"].append(f"{name} -> {os.path.basename(dest)}")
            except Exception as e:  # noqa: BLE001
                log.warning("could not move %s: %s", name, e)
                self.review(name, f"your pick could not be moved: {e}")
                report["review"].append(f"{name}: {e}")

    def notify(self, report):
        if not self.cfg.apprise_urls or not any(report.values()):
            return
        lines = []
        if report["moved"]:
            lines += [f"Moved {len(report['moved'])}:"] + [f"- {x}" for x in report["moved"]]
        if report["review"]:
            lines += [f"Needs review {len(report['review'])}:"] + [f"- {x}" for x in report["review"]]
        if report["errors"]:
            lines += [f"Errors {len(report['errors'])}:"] + [f"- {x}" for x in report["errors"]]
        try:
            import apprise
            a = apprise.Apprise()
            for u in self.cfg.apprise_urls:
                a.add(u)
            a.notify(title="Spudnik", body="\n".join(lines))
        except Exception:  # noqa: BLE001
            log.exception("notification failed")

    def loop(self):
        while True:
            try:
                self.scan()
            except Exception:  # noqa: BLE001
                log.exception("scan failed")
            self.wake.wait(self.cfg.scan_minutes * 60)
            self.wake.clear()
