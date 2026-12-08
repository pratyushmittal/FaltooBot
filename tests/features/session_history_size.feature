Feature: Session history size management

  Scenario: Auto-compaction archives and trims obsolete history
    Given a session with earlier turns before an auto-compaction reply
    When an answer turn triggers auto-compaction
    Then pre-compaction items are moved to an archive file
    And the active messages file keeps only the post-compaction window

  Scenario: Generated images are stored by workspace path and hydrated on replay
    Given a session with a generated image response
    When the assistant generates an image
    Then messages.json stores the image path instead of inline base64
    And trimming history for a follow-up hydrates the image bytes from disk

  Scenario: Opening an existing session does not rewrite messages.json
    Given an existing normalized session
    When get_session is called again
    Then messages.json is not rewritten

  Scenario: Update migration archives compacted prefixes and offloads inline generated images
    Given a legacy messages.json with pre-compaction turns and an inline generated image
    When session cleanup migrations run
    Then pre-compaction items are archived and inline generated images are offloaded
