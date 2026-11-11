Feature: Image tool for each login

  Scenario Outline: Each login gets one working image tool
    Given the user signs in with <login>
    When the assistant gets its tools
    Then its image tool is <tool>

    Examples:
      | login   | tool             |
      | ChatGPT | generate_image   |
      | API key | image_generation |
