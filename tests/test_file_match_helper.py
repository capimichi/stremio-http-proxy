from stremio_http_proxy.enum.file_match_strategy_enum import FileMatchStrategyEnum
from stremio_http_proxy.helper.file_match_helper import (
    build_file_target,
    rank_torrent_files,
    select_torrent_file,
)


def test_rank_prefers_exact_filename_over_native_index():
    files = [
        {"id": 1, "path": "Show.S01E01.mkv", "length": 1_000},
        {"id": 2, "path": "Show.S01E05.mkv", "length": 2_000},
    ]
    target = build_file_target(index=1, filename="Show.S01E05.mkv")

    ranked = rank_torrent_files(files, target)

    assert ranked[0].file_id == 2
    assert ranked[0].strategy == FileMatchStrategyEnum.FILENAME_EXACT
    assert "filename_exact" in ranked[0].reasons
    assert "legacy_index" in ranked[1].reasons


def test_select_single_video_file():
    files = [
        {"id": 4, "path": "Movie.mkv"},
        {"id": 5, "path": "Movie.srt"},
    ]

    resolved = select_torrent_file(rank_torrent_files(files, build_file_target()))

    assert resolved is not None
    assert resolved.file_id == 4
    assert resolved.strategy == FileMatchStrategyEnum.SINGLE_VIDEO


def test_select_returns_none_without_confident_match():
    files = [{"id": 1, "path": "unknown-a.mkv"}, {"id": 2, "path": "unknown-b.mkv"}]

    resolved = select_torrent_file(rank_torrent_files(files, build_file_target()))

    assert resolved is None


def test_select_returns_none_on_equal_episode_match():
    files = [
        {"id": 1, "path": "Show.S01E05.1080p.mkv"},
        {"id": 2, "path": "Show.S01E05.720p.mkv"},
    ]
    target = build_file_target(content_id="tt123:1:5", content_type="series")

    resolved = select_torrent_file(rank_torrent_files(files, target))

    assert resolved is None


def test_legacy_index_alone_is_not_enough():
    files = [{"id": 2, "path": "unknown-a.mkv"}, {"id": 3, "path": "unknown-b.mkv"}]
    target = build_file_target(index=2)

    resolved = select_torrent_file(rank_torrent_files(files, target))

    assert resolved is None


def test_video_size_match_resolves_file():
    files = [
        {"id": 1, "path": "unknown-a.mkv", "length": 100},
        {"id": 2, "path": "unknown-b.mkv", "length": 2_000_000_000},
    ]
    target = build_file_target(video_size=2_000_000_000)

    resolved = select_torrent_file(rank_torrent_files(files, target))

    assert resolved is not None
    assert resolved.file_id == 2
    assert resolved.strategy == FileMatchStrategyEnum.SIZE_MATCH


def test_non_episode_files_are_penalized():
    files = [
        {"id": 1, "path": "Movie.sample.mkv", "length": 50_000_000},
        {"id": 2, "path": "Movie.mkv", "length": 2_000_000_000},
    ]
    target = build_file_target(video_size=2_000_000_000)

    ranked = rank_torrent_files(files, target)

    assert ranked[0].file_id == 2
    assert ranked[-1].file_id == 1
    assert ranked[-1].score < 0
    assert "non_episode_penalty" in ranked[-1].reasons


def test_generic_video_filename_matches_episode_from_directory():
    files = [
        {"id": 1, "path": "Show S01E03 1080p/video.mkv", "length": 2_000_000_000},
        {"id": 2, "path": "Show S01E04 1080p/video.mkv", "length": 2_000_000_000},
    ]
    target = build_file_target(filename="video.mkv", content_id="tt123:1:3", content_type="series")

    resolved = select_torrent_file(rank_torrent_files(files, target))

    assert resolved is not None
    assert resolved.file_id == 1
    assert resolved.strategy == FileMatchStrategyEnum.EPISODE
    assert "episode_folder" in rank_torrent_files(files, target)[0].reasons


def test_season_and_episode_directories_with_generic_filename():
    files = [
        {"id": 1, "path": "Show/Season 1/Episode 3/video.mkv", "length": 2_000_000_000},
        {"id": 2, "path": "Show/Season 1/Episode 4/video.mkv", "length": 2_000_000_000},
    ]
    target = build_file_target(content_id="tt123:1:3", content_type="series")

    resolved = select_torrent_file(rank_torrent_files(files, target))

    assert resolved is not None and resolved.file_id == 1


def test_folder_name_matches_generic_movie_file():
    files = [
        {"id": 1, "path": "Movie.Name.2020.1080p/video.mkv", "length": 5_000_000_000},
        {"id": 2, "path": "Movie.Name.2020.1080p/Extras/featurette.mkv", "length": 200_000_000},
    ]
    target = build_file_target(filename="Movie.Name.2020.1080p.mkv", content_id="tt9999999", content_type="movie")

    resolved = select_torrent_file(rank_torrent_files(files, target))

    assert resolved is not None
    assert resolved.file_id == 1
    assert resolved.strategy == FileMatchStrategyEnum.FOLDER_MATCH


def test_folder_name_partial_match_on_target_path():
    files = [
        {"id": 1, "path": "ReleaseRoot/Movie Name (2020)/video.mkv", "length": 5_000_000_000},
        {"id": 2, "path": "ReleaseRoot/Movie Name (2020)/Extras/video.mkv", "length": 200_000_000},
    ]
    target = build_file_target(filename="Movie Name (2020)/video.mkv")

    resolved = select_torrent_file(rank_torrent_files(files, target))

    assert resolved is not None
    assert resolved.file_id == 1
    assert "folder_name_exact" in rank_torrent_files(files, target)[0].reasons


def test_range_folder_is_not_scored_as_episode_folder():
    files = [
        {"id": 1, "path": "Futurama.S01E01-09.ITA-ENG/Futurama.S01E01.mkv", "length": 2_000_000_000},
        {"id": 2, "path": "Futurama.S01E01-09.ITA-ENG/Futurama.S01E09.mkv", "length": 2_000_000_000},
    ]
    target = build_file_target(content_id="tt0149460:1:9", content_type="series")

    resolved = select_torrent_file(rank_torrent_files(files, target))

    assert resolved is not None
    assert resolved.file_id == 2
    assert resolved.strategy == FileMatchStrategyEnum.EPISODE


def test_generic_filenames_in_season_dirs_without_episode_are_ambiguous():
    files = [
        {"id": 1, "path": "Season 1/video.mkv", "length": 2_000_000_000},
        {"id": 2, "path": "Season 2/video.mkv", "length": 2_000_000_000},
    ]
    target = build_file_target(filename="video.mkv", content_id="tt123:2:1", content_type="series")

    assert select_torrent_file(rank_torrent_files(files, target)) is None


def test_season_folder_episode_in_directory_not_in_filename():
    files = [
        {"id": 1, "path": "Show/Season 1/03/video.mkv", "length": 2_000_000_000},
        {"id": 2, "path": "Show/Season 2/03/video.mkv", "length": 2_000_000_000},
    ]
    target = build_file_target(content_id="tt123:2:3", content_type="series")

    resolved = select_torrent_file(rank_torrent_files(files, target))

    assert resolved is not None and resolved.file_id == 2
