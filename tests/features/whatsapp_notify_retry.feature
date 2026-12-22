Feature: WhatsApp notification batching and retry on disconnect

  Scenario: Failed pre-answer notifications batch into a single reply after reconnect
    Given a queued WhatsApp notification while the network and socket are down
    When the poller fails delivery, another notification arrives, and WhatsApp reconnects
    Then WhatsApp was marked disconnected after the failed send
    And both notifications are answered together in a single reply

  Scenario: Post-answer send disconnect resends without a duplicate LLM call
    Given a queued WhatsApp notification whose model reply succeeds while the socket is closed
    When the notification poller attempts delivery and then reconnects
    Then WhatsApp was marked disconnected after the failed send
    And the reply is sent once without calling the model again

  Scenario: Slash commands preserve pending notifications for later delivery
    Given a chat has a pending notification waiting to be delivered
    When a status slash command runs on that chat
    Then the chat remains marked for pending notification delivery
