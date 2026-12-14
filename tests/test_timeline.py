from pathlib import Path

from msx_channels.media import Asset
from msx_channels.store import Store
from msx_channels.timeline import Timeline


def asset(key, durations=(2.0, 2.0)):
    return Asset(key, Path('/tmp') / key, tuple((d, f'segment-{n:06d}.ts') for n, d in enumerate(durations)))


def test_switch_preserves_published_segments_and_sequences():
    first, second = asset('a'), asset('b', (2.0, 1.3))
    timeline = Timeline(first, now=100)
    published = list(timeline.entries)
    timeline.select(second)
    timeline.tick(101)
    assert list(timeline.entries)[:len(published)] == published
    assert timeline.entries[-1].asset == 'b'
    assert timeline.entries[-1].boundary
    sequences = [e.sequence for e in timeline.entries]
    assert sequences == list(range(sequences[0], sequences[-1] + 1))
    assert '#EXT-X-ENDLIST' not in timeline.manifest('http://test')


def test_discontinuity_sequence_survives_sliding_window():
    timeline = Timeline(asset('a', (0.25,)), now=100)
    for now in range(101, 200):
        timeline.tick(now)
    first = timeline.entries[0]
    manifest = timeline.manifest('http://test')
    assert f'#EXT-X-DISCONTINUITY-SEQUENCE:{first.discontinuity - 1}' in manifest
    assert first.start >= 178
    assert len(timeline.entries) < 105


def test_hdr_init_map_tracks_source_and_sliding_window():
    def hdr(key):
        return Asset(key, Path(key), ((2.0, 'segment-000000.m4s'),), video_range='PQ')

    timeline = Timeline(hdr('first'), now=100)
    timeline.select(hdr('second'))
    timeline.tick(101)
    playlist = timeline.manifest('http://tv')
    assert '#EXT-X-VERSION:7' in playlist
    for key in ('first', 'second'):
        index = playlist.index(f'#EXT-X-MAP:URI="http://tv/segments/{key}/init.mp4"')
        assert index < playlist.index(f'http://tv/segments/{key}/segment-000000.m4s')
    timeline.tick(140)
    playlist = timeline.manifest('http://tv')
    assert 'first' not in playlist
    assert '#EXT-X-MAP:URI="http://tv/segments/second/init.mp4"' in playlist


def test_source_tracks_actual_switch_even_for_identical_content():
    shared = asset('a')
    timeline = Timeline(shared, now=100, source='first.mp4')
    published = list(timeline.entries)
    timeline.select(shared, source='duplicate.mp4')
    timeline.tick(100)
    assert timeline.source == 'first.mp4'
    timeline.tick(101)
    assert timeline.source == 'duplicate.mp4'
    assert list(timeline.entries)[:len(published)] == published
    timeline.select(asset('b'), source='new.mp4')
    assert timeline.source == 'duplicate.mp4'
    timeline.tick(103)
    assert timeline.source == 'new.mp4'


def test_channel_identity_persists_across_edit_and_restart(tmp_path):
    path = tmp_path / 'channels.db'
    store = Store(path)
    identifier = store.save('Channel', 'old.mp4', 0)
    assert store.save('New title', 'new.mov', 90, identifier) == identifier
    store.close()
    store = Store(path)
    assert store.all()[0]['id'] == identifier
    assert store.all()[0]['video'] == 'new.mov'
    store.delete(identifier)
    assert store.all() == []
    store.close()
