import os
import re

from stremio_http_proxy.enum.file_match_strategy_enum import FileMatchStrategyEnum
from stremio_http_proxy.model.file_target import FileTarget
from stremio_http_proxy.model.resolved_file import ResolvedFile
from stremio_http_proxy.model.scored_file import ScoredFile

VIDEO_EXTENSIONS = {
    ".mkv",
    ".mp4",
    ".avi",
    ".m4v",
    ".mov",
    ".mpg",
    ".mpeg",
    ".ts",
    ".webm",
    ".flv",
    ".vob",
    ".wmv",
    ".m2ts",
}

FILENAME_EXACT_SCORE = 100
FILENAME_NORMALIZED_SCORE = 90
FILENAME_PARTIAL_SCORE = 40
GENERIC_FILENAME_SCORE = 20
FOLDER_NAME_SCORE = 85
FOLDER_NAME_PARTIAL_SCORE = 45
VIDEO_SIZE_SCORE = 60
EPISODE_FILENAME_SCORE = 35
EPISODE_FOLDER_SCORE = 30
EPISODE_FOLDER_NUMBER_SCORE = 25
EPISODE_PATH_SCORE = 20
LEGACY_INDEX_SCORE = 5
NON_EPISODE_PENALTY = -100
SMALL_FILE_PENALTY = -50

MIN_RESOLVE_SCORE = EPISODE_PATH_SCORE
MIN_RESOLVE_MARGIN = 10
MIN_PARTIAL_NAME_LENGTH = 12
MIN_FOLDER_PARTIAL_LENGTH = 8
SMALL_FILE_BYTES = 10 * 1024 * 1024
VIDEO_SIZE_TOLERANCE_BYTES = 1024 * 1024

NON_EPISODE_PATTERN = re.compile(r"(^|[^a-z0-9])(samples?|trailers?|extras?|featurettes?)([^a-z0-9]|$)", re.IGNORECASE)
NON_EPISODE_DIRECTORIES = {"sample", "samples", "trailer", "trailers", "extra", "extras", "featurette", "featurettes"}
GENERIC_FILENAME_STEMS = {"video", "movie", "film", "stream", "main"}
SEASON_TOKEN_PATTERN = re.compile(
    r"\b(?:season|stagione|stagioni|saison|staffel|temporada|series|s)\s*[._-]?\s*\d{1,2}\b",
    re.IGNORECASE,
)
LEAF_X_FILENAME_PATTERN = re.compile(r"\b\d{1,2}[xX]\d{1,2}\b")
# Pack/season range folders ("Show.S01E01-09", "Stagioni 1-5") describe a
# span, not one episode: never score them as episode directories.
RANGE_DIRECTORY_PATTERN = re.compile(
    r"\b(?:s\d{1,2}[._-]?e\d{1,3}\s*[-~–—]\s*(?:s\d{1,2}[._-]?)?e?\d{1,3}"
    r"|s\d{1,2}\s*[-~–—]\s*s?\d{1,2}"
    r"|(?:season|stagion[ei]|saison|staffel|temporada)\s*\d{1,2}\s*[-~–—]\s*\d{1,2})\b",
    re.IGNORECASE,
)

DECISIVE_STRATEGIES = {
    FileMatchStrategyEnum.FILENAME_EXACT,
    FileMatchStrategyEnum.FILENAME_NORMALIZED,
    FileMatchStrategyEnum.FOLDER_MATCH,
}


def build_file_target(
    index: int | None = None,
    filename: str | None = None,
    video_size: int | None = None,
    content_id: str | None = None,
    content_type: str | None = None,
) -> FileTarget:
    return FileTarget(
        file_index=index if index is not None and index > 0 else None,
        filename=filename.strip() if isinstance(filename, str) and filename.strip() else None,
        video_size=video_size if video_size is not None and video_size > 0 else None,
        content_id=content_id,
        content_type=content_type,
    )


def rank_torrent_files(file_stats: list[dict], target: FileTarget) -> list[ScoredFile]:
    video_files = [file for file in file_stats if _is_video_file(file)]
    if not video_files:
        return []

    season, episode = _parse_episode(target.content_id, target.content_type)
    patterns = _build_episode_patterns(season, episode) if season is not None and episode is not None else None
    target_basename = _basename(target.filename) if target.filename else None
    target_normalized = _normalize_filename(target.filename) if target.filename else None
    target_stem = _file_stem(target_basename) if target_basename else None
    target_stem_normalized = _normalize_text(target_stem) if target_stem else None
    target_is_generic = _is_generic_stem(target_stem_normalized)
    target_dir_normalized = [
        _normalize_text(part) for part in _dir_parts(target.filename or "") if _normalize_text(part)
    ]

    scored_files = []
    for file in video_files:
        path = str(file.get("path", ""))
        filename = _basename(path)
        dir_parts = _dir_parts(path)
        file_id = _to_int(file.get("id"))
        length = _to_int(file.get("length"))
        if file_id is None or file_id <= 0:
            continue

        score = 0
        reasons: list[str] = []
        strategy = FileMatchStrategyEnum.UNRESOLVED

        if target_basename and filename:
            if target_is_generic:
                # "video.mkv" may be every file in the torrent: it identifies
                # nothing by itself, the folder/episode/size signals decide.
                if target_stem_normalized and _normalize_text(_file_stem(filename)) == target_stem_normalized:
                    score += GENERIC_FILENAME_SCORE
                    reasons.append("filename_generic")
            elif filename.lower() == target_basename.lower():
                score += FILENAME_EXACT_SCORE
                reasons.append("filename_exact")
                strategy = FileMatchStrategyEnum.FILENAME_EXACT
            elif target_normalized and _normalize_filename(filename) == target_normalized:
                score += FILENAME_NORMALIZED_SCORE
                reasons.append("filename_normalized")
                strategy = FileMatchStrategyEnum.FILENAME_NORMALIZED
            elif target_normalized and _is_partial_name_match(target_normalized, _normalize_filename(filename)):
                score += FILENAME_PARTIAL_SCORE
                reasons.append("filename_partial")
                if strategy == FileMatchStrategyEnum.UNRESOLVED:
                    strategy = FileMatchStrategyEnum.FILENAME_PARTIAL

        folder_match = _match_folder(dir_parts, target_stem_normalized, target_dir_normalized)
        if folder_match is not None:
            folder_score, folder_reason = folder_match
            score += folder_score
            reasons.append(folder_reason)
            if strategy == FileMatchStrategyEnum.UNRESOLVED:
                strategy = (
                    FileMatchStrategyEnum.FOLDER_MATCH
                    if folder_reason == "folder_name_exact"
                    else FileMatchStrategyEnum.FOLDER_PARTIAL_MATCH
                )

        if target.video_size and length is not None and abs(length - target.video_size) <= VIDEO_SIZE_TOLERANCE_BYTES:
            score += VIDEO_SIZE_SCORE
            reasons.append("video_size")
            if strategy == FileMatchStrategyEnum.UNRESOLVED:
                strategy = FileMatchStrategyEnum.SIZE_MATCH

        if patterns is not None:
            if patterns["filename"].search(filename) or patterns["filename_x"].search(filename):
                score += EPISODE_FILENAME_SCORE
                reasons.append("episode_filename")
                if strategy == FileMatchStrategyEnum.UNRESOLVED:
                    strategy = FileMatchStrategyEnum.EPISODE
            elif (folder_episode := _folder_episode_match(dir_parts, patterns, season, episode)) is not None:
                folder_score, folder_reason = folder_episode
                score += folder_score
                reasons.append(folder_reason)
                if strategy == FileMatchStrategyEnum.UNRESOLVED:
                    strategy = FileMatchStrategyEnum.EPISODE
            elif _in_season_folder(path, patterns) and patterns["episode_anywhere"].search(filename):
                score += EPISODE_FOLDER_NUMBER_SCORE
                reasons.append("episode_folder_number")
                if strategy == FileMatchStrategyEnum.UNRESOLVED:
                    strategy = FileMatchStrategyEnum.EPISODE
            elif patterns["filename"].search(path) or patterns["filename_x"].search(path):
                score += EPISODE_PATH_SCORE
                reasons.append("episode_path")
                if strategy == FileMatchStrategyEnum.UNRESOLVED:
                    strategy = FileMatchStrategyEnum.EPISODE

        if target.file_index is not None and file_id == target.file_index:
            score += LEGACY_INDEX_SCORE
            reasons.append("legacy_index")

        non_episode = bool(NON_EPISODE_PATTERN.search(filename))
        if not non_episode and _has_non_episode_directory(dir_parts):
            # A show literally named "Extras" keeps its episode hits.
            filename_has_episode = patterns is not None and (
                patterns["filename"].search(filename) or patterns["filename_x"].search(filename)
            )
            non_episode = not filename_has_episode
        if non_episode:
            score += NON_EPISODE_PENALTY
            reasons.append("non_episode_penalty")

        if length is not None and length < SMALL_FILE_BYTES:
            score += SMALL_FILE_PENALTY
            reasons.append("small_file_penalty")

        scored_files.append(
            ScoredFile(
                file_id=file_id,
                path=path,
                length=length,
                score=score,
                strategy=strategy,
                reasons=reasons,
            )
        )

    scored_files.sort(key=lambda file: (-file.score, file.file_id))
    return scored_files


def select_torrent_file(scored_files: list[ScoredFile]) -> ResolvedFile | None:
    if not scored_files:
        return None

    best = scored_files[0]
    if len(scored_files) == 1:
        return _to_resolved_file(best, FileMatchStrategyEnum.SINGLE_VIDEO)

    runner_up = scored_files[1]
    if best.score < MIN_RESOLVE_SCORE:
        return None

    margin = best.score - runner_up.score
    if margin >= MIN_RESOLVE_MARGIN:
        return _to_resolved_file(best, best.strategy)

    if best.strategy in DECISIVE_STRATEGIES and margin > 0:
        return _to_resolved_file(best, best.strategy)

    return None


def _to_resolved_file(file: ScoredFile, strategy: FileMatchStrategyEnum) -> ResolvedFile:
    return ResolvedFile(
        file_id=file.file_id,
        path=file.path,
        length=file.length,
        score=file.score,
        strategy=strategy,
    )


def _is_video_file(file: dict) -> bool:
    path = str(file.get("path", ""))
    extension = os.path.splitext(path.lower())[1]
    return extension in VIDEO_EXTENSIONS


def _basename(value: str) -> str:
    return value.replace("\\", "/").strip().split("/")[-1]


def _normalize_filename(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", _basename(value).lower())


def _normalize_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _dir_parts(value: str) -> list[str]:
    return [part for part in value.replace("\\", "/").strip().split("/")[:-1] if part]


def _file_stem(value: str) -> str:
    """"video.mkv" -> "video"; names without extension stay unchanged."""
    stem, _ = os.path.splitext(value)
    return stem


def _is_generic_stem(stem: str | None) -> bool:
    if not stem:
        return False
    normalized = _normalize_text(stem)
    return normalized in GENERIC_FILENAME_STEMS


def _has_non_episode_directory(dir_parts: list[str]) -> bool:
    for part in dir_parts:
        tokens = re.findall(r"[a-z0-9]+", part.lower())
        if any(token in NON_EPISODE_DIRECTORIES for token in tokens):
            return True
    return False


def _folder_episode_match(
    dir_parts: list[str],
    patterns: dict[str, re.Pattern],
    season: int,
    episode: int,
) -> tuple[int, str] | None:
    """Episode info carried by directory names (the file itself may be a generic video.mkv)."""
    if not dir_parts:
        return None
    for part in dir_parts:
        if RANGE_DIRECTORY_PATTERN.search(part):
            continue
        if patterns["filename"].search(part) or patterns["filename_x"].search(part):
            return EPISODE_FOLDER_SCORE, "episode_folder"
        if LEAF_X_FILENAME_PATTERN.fullmatch(part.strip()):
            match = LEAF_X_FILENAME_PATTERN.search(part)
            if match and match.group(0).lower() == f"{season}x{episode}":
                return EPISODE_FOLDER_SCORE, "episode_folder"

    leaf = dir_parts[-1]
    if RANGE_DIRECTORY_PATTERN.search(leaf) or SEASON_TOKEN_PATTERN.search(leaf):
        # "Season 1" alone (generic video.mkv) carries no episode number.
        return None
    ancestors = dir_parts[:-1]
    has_season_dir = any(SEASON_TOKEN_PATTERN.search(part) for part in ancestors)
    in_target_season = any(patterns["season_folder"].search(part) for part in ancestors)
    if has_season_dir and not in_target_season:
        return None
    if patterns["folder_episode"].search(leaf) or patterns["episode_start"].search(leaf):
        return EPISODE_FOLDER_SCORE, "episode_folder"
    if patterns["episode_anywhere"].search(leaf):
        return EPISODE_FOLDER_SCORE, "episode_folder"
    return None


def _match_folder(
    dir_parts: list[str],
    target_stem_normalized: str | None,
    target_dir_normalized: list[str],
) -> tuple[int, str] | None:
    if not dir_parts:
        return None
    dirs_normalized = [normalized for normalized in (_normalize_text(part) for part in dir_parts) if normalized]
    target_candidates = list(target_dir_normalized)
    if target_stem_normalized and not _is_generic_stem(target_stem_normalized):
        target_candidates.append(target_stem_normalized)
    for target in target_candidates:
        for candidate in dirs_normalized:
            if target == candidate:
                return FOLDER_NAME_SCORE, "folder_name_exact"
            if (
                min(len(target), len(candidate)) >= MIN_FOLDER_PARTIAL_LENGTH
                and (target in candidate or candidate in target)
            ):
                return FOLDER_NAME_PARTIAL_SCORE, "folder_name_partial"
    return None


def _is_partial_name_match(target_name: str, candidate_name: str) -> bool:
    if not target_name or not candidate_name:
        return False
    if min(len(target_name), len(candidate_name)) < MIN_PARTIAL_NAME_LENGTH:
        return False
    return target_name in candidate_name or candidate_name in target_name


def _to_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _parse_episode(content_id: str | None, content_type: str | None) -> tuple[int | None, int | None]:
    if not content_id or not (content_type == "series" or ":" in content_id):
        return None, None
    parts = content_id.split(":")
    if len(parts) < 3:
        return None, None
    try:
        return int(parts[1]), int(parts[2])
    except (ValueError, IndexError):
        return None, None


def _build_episode_patterns(season: int, episode: int) -> dict[str, re.Pattern]:
    return {
        "filename": re.compile(rf"[sS]0*{season}[^a-zA-Z0-9]*[eE]0*{episode}(?![0-9])"),
        "filename_x": re.compile(rf"\b0*{season}[xX]0*{episode}(?![0-9])"),
        "folder_episode": re.compile(
            rf"\b(?:[eE]p?(?:isode)?[^a-zA-Z0-9]*|#\s*)0*{episode}(?![0-9])",
            re.IGNORECASE,
        ),
        "episode_start": re.compile(rf"^0*{episode}(?![0-9])"),
        "episode_anywhere": re.compile(rf"\b0*{episode}(?![0-9])"),
        "season_folder": re.compile(
            rf"\b(?:season|stagion[ei]|saison|staffel|temporada|series)[\s._]*0*{season}(?!\s*[-~–—/]\s*[sS]?\d+)\b"
            rf"|\b[sS]0*{season}(?!\s*[-~–—/]\s*[sS]?\d+)\b",
            re.IGNORECASE,
        ),
    }


def _in_season_folder(path: str, patterns: dict[str, re.Pattern]) -> bool:
    dir_parts = path.replace("\\", "/").strip().split("/")[:-1]
    return any(patterns["season_folder"].search(part) for part in dir_parts)
