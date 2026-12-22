Feature: MCP v2 client and OAuth 2.1 support

  Scenario: Configured MCP v2 server exposes lazy list and call meta-tools
    Given a running MCP v2 HTTP server requiring a bearer header
    And faltoobot is configured with that MCP server in config.toml
    When a session turn lists and invokes the MCP tool
    Then both MCP meta-tool calls succeed and return the server data
    And config status redacts the MCP header secret

  Scenario: OAuth 2.1 login persists tokens and authorizes subsequent MCP calls
    Given a running OAuth 2.1 protected MCP v2 HTTP server
    When the user runs mcp-login for that server
    Then OAuth tokens are saved privately and oauth is enabled in config.toml
    And subsequent background MCP tool calls succeed using the stored token

  Scenario: Unauthenticated OAuth MCP server returns a clear login hint without crashing
    Given an OAuth MCP server configured with no stored tokens
    When the model lists tools on that MCP server
    Then the tool returns a login hint instead of raising an error
