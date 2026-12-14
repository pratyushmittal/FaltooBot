Feature: WhatsApp video message handling

  Scenario: Video message with caption is saved to the workspace with metadata
    Given an allowlisted WhatsApp chat
    When the user sends an 18-second video with a caption
    Then the video is saved in the session workspace
    And the turn prompt includes the caption and video metadata

  Scenario: Video note without caption is saved and keeps reply context
    Given an allowlisted WhatsApp chat
    When the user sends a video note replying to an earlier message
    Then the video is saved in the session workspace
    And the turn prompt includes the quoted message and video metadata
