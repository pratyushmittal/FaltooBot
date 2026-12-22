Feature: Session write cancellation safety

  Scenario: Cancelling an in-flight set_messages waits for disk write before unwinding
    Given a session with a delayed first set_messages write
    When the first write task is cancelled and a newer turn writes after cancellation
    Then the cancelled task raises CancelledError only after its write completes
    And messages.json preserves the newer turn
