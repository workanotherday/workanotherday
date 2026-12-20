# AI assistants

Connect your AI assistant to ask about your contracts, invoices and taxes. If you allow changes, it can also track your
time, draft invoices and record payments.

## What to ask {#asking}

With either kind of access:

- "How many days off do I have left this year?"
- "What do I pay ZUS and the tax office this month, and by when?"
- "Which invoices are not paid yet?"

With **Read and change** access:

- "Book 24 December off."
- "Draft November's invoice."
- "The client paid the last invoice yesterday. Record it."

An assistant can't issue invoices, send them or file returns. You do that on the site.

The company that runs your assistant sees your questions, its answers and the records it reads.

## Connecting {#connecting}

Follow the steps for your assistant below. The server's address is:

```
{{ mcp_address }}
```

Claude, ChatGPT and Codex send you here to log in. Choose the assistant's [access](/guide/account/#assistants) and
select **Connect**. The others need an API token.

### Claude on the web, desktop and phone {#claude}

1. Open [Connectors](https://claude.ai/customize/connectors) in Claude.
2. Select **Add**, then **Add custom connector**.
3. Enter the server's address and select **Continue**.
4. Keep the sign-in settings Claude detected and select **Add**.
5. If the connector shows **Connect**, select it. Log in and choose the access.

Once added, the connector works in Claude on all your devices.

On a Team or Enterprise plan, an owner adds the connector, and each person connects to their own account.

### ChatGPT on the web {#chatgpt}

1. Open [Plugins](https://chatgpt.com/plugins) in ChatGPT.
2. Select the plus button, then **Add custom MCP server**.
3. Enter a name, and the server's address as the **Server URL**.
4. Choose **OAuth** for authentication.
5. Select **I understand and want to continue**, then **Create as a plugin**.
6. Install the plugin. Log in and choose the access.

In a conversation, type `@` and select the plugin.

### Claude Code {#claude-code}

Run in a terminal:

```
claude mcp add --transport http --scope user {{ mcp_name }} {{ mcp_address }}
claude mcp login {{ mcp_name }}
```

### Codex {#codex}

Run in a terminal:

```
codex mcp add {{ mcp_name }} --url {{ mcp_address }}
```

### With an API token {#token}

In Settings, select **New token** under **API tokens**. Choose its access and copy the token. In the steps below, put it
where you see `YOUR_TOKEN`.

### ChatGPT desktop app {#chatgpt-desktop}

Add to `~/.codex/config.toml`:

```
[mcp_servers.{{ mcp_name }}]
url = "{{ mcp_address }}"
http_headers = { "Authorization" = "Bearer YOUR_TOKEN" }
```

### Cursor {#cursor}

Add to `~/.cursor/mcp.json`:

```
{
  "mcpServers": {
    "{{ mcp_name }}": {
      "url": "{{ mcp_address }}",
      "headers": { "Authorization": "Bearer YOUR_TOKEN" }
    }
  }
}
```

### GitHub Copilot in VS Code {#vs-code}

Add to `~/.copilot/mcp-config.json`:

```
{
  "mcpServers": {
    "{{ mcp_name }}": {
      "type": "http",
      "url": "{{ mcp_address }}",
      "headers": { "Authorization": "Bearer YOUR_TOKEN" },
      "tools": ["*"]
    }
  }
}
```

### Antigravity CLI {#antigravity}

Run in a terminal:

```
agy mcp add --type http --header "Authorization: Bearer YOUR_TOKEN" \
    {{ mcp_name }} {{ mcp_address }}
```

### Other assistants {#other}

An assistant can connect if it supports remote [MCP](https://modelcontextprotocol.io) servers and lets you set a
request header. Set this one:

```
Authorization: Bearer YOUR_TOKEN
```

## Tools {#tools}

Your assistant chooses the tools it needs. With **Read** access, it has only the tools marked Read.

<div class="tools" markdown>

{{ tools }}

</div>
