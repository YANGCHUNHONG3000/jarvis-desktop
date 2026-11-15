from runtime.resume_checkpoint import (
    InMemoryResumeCheckpointStore,
    ResumeCheckpoint,
)


def test_checkpoint_survives_peek_and_records_resume_transition():
    store = InMemoryResumeCheckpointStore()
    checkpoint = ResumeCheckpoint(("第二段。", "第三段。"), "conv-old")
    store.save(checkpoint)

    assert store.peek() == checkpoint
    assert store.peek() == checkpoint
    assert store.consume() == checkpoint
    assert store.peek() is None
    assert store.history[-1].state == "resumed"


def test_checkpoint_is_superseded_only_after_replacement_is_accepted():
    store = InMemoryResumeCheckpointStore()
    store.save(ResumeCheckpoint(("剩余内容。",), "conv-old"))

    # Merely receiving/interpreting another utterance does not touch the store.
    assert store.peek() is not None
    store.supersede("task-new")

    assert store.peek() is None
    assert store.history[-1].state == "superseded"
    assert store.history[-1].replacement_task_id == "task-new"


def test_checkpoint_store_is_replaceable_contract():
    """A durable memory adapter exposes current and previous-task recovery."""
    store = InMemoryResumeCheckpointStore()
    for name in (
        "save", "peek", "peek_previous", "consume", "consume_previous",
        "supersede", "cancel",
    ):
        assert callable(getattr(store, name))


def test_nested_resume_returns_prior_cursor_and_preserves_current_task():
    store = InMemoryResumeCheckpointStore()
    story = ResumeCheckpoint(("故事中段。", "故事结尾。"), "task-story")
    recitation = ResumeCheckpoint(("出师表中段。",), "task-recitation")

    store.save(story)
    store.supersede("task-recitation")
    store.save(recitation)

    assert store.peek() == recitation
    assert store.peek_previous().segments == story.segments
    assert store.consume_previous().segments == story.segments
    assert store.peek() is None
    assert store.peek_previous() == recitation
    assert store.consume_previous() == recitation
