from pathlib import Path

from trusted_researcher.acquisition import media_documents


def test_media_transcript_preserves_timestamps_and_language(monkeypatch) -> None:
    monkeypatch.setattr(media_documents.shutil, "which", lambda value: value)
    monkeypatch.setattr(
        media_documents,
        "_probe",
        lambda source, executable: {
            "format": {"duration": "2.5"},
            "streams": [{"codec_type": "audio", "index": 0}],
        },
    )
    monkeypatch.setattr(
        media_documents,
        "_embedded_subtitles",
        lambda source, probe, executable: [("zh", "WEBVTT\n\n00:00.000 --> 00:01.000\n字幕")],
    )

    def transcribe(_: Path):
        return (
            [
                media_documents.TranscriptSegment(
                    start_seconds=0,
                    end_seconds=1.25,
                    text="跨语言证据",
                )
            ],
            "zh",
            0.99,
            "fixture",
        )

    result = media_documents.normalize_media_document(
        b"RIFFfixture",
        "audio/wav",
        filename="sample.wav",
        transcriber=transcribe,
    )
    markdown = result.markdown.decode()
    assert result.kind == "audio"
    assert result.duration_seconds == 2.5
    assert result.detected_language == "zh"
    assert result.subtitle_stream_count == 1
    assert "[00:00:00.000 --> 00:00:01.250] 跨语言证据" in markdown
