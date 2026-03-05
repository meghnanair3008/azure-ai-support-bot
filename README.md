# Azure AI Support Bot

Internal tech support automation suite built on Azure Functions. Includes a **Slack chatbot**, a **Voice AI agent**, and a **Teams bot** — all integrated with Azure AI Foundry and ServiceNow.

---

## Projects

| Folder | Description |
|--------|-------------|
| `slack_bot/` | Slack chatbot — answers tech support questions and creates ServiceNow tickets via chat |
| `voice_agent/` | Voice AI agent — handles inbound PSTN calls via Azure Communication Services |

---

## Architecture

```
Slack / Teams / PSTN Call
        │
Azure Bot Service / Azure Event Grid
        │
Azure Function App (Python)
        ├── Slack Bot    → Azure AI Foundry Agent → ServiceNow
        └── Voice Agent → Azure Cognitive Services (TTS + STT) → ServiceNow
```

Full architecture details are in the `/docs` folder.

---

## Environment Variables

Both function apps require the following environment variables set in `local.settings.json` (local) or Azure Function App Configuration (deployed).

### Slack Bot (`slack_bot/`)

| Variable | Description |
|----------|-------------|
| `AI_FOUNDRY_ENDPOINT` | Azure AI Foundry project endpoint URL |
| `AI_FOUNDRY_AGENT_ID` | ID of the deployed AI Foundry agent |
| `SERVICENOW_INSTANCE` | ServiceNow hostname (e.g. `myco.service-now.com`) |
| `SERVICENOW_USERNAME` | ServiceNow API user login |
| `SERVICENOW_PASSWORD` | ServiceNow API user password |
| `MICROSOFT_APP_ID` | Azure Bot Service app registration client ID |
| `MICROSOFT_APP_PASSWORD` | Azure Bot Service app registration client secret |
| `MICROSOFT_APP_TENANT_ID` | Azure AD tenant ID (defaults to `botframework.com`) |

### Voice Agent (`voice_agent/`)

| Variable | Description |
|----------|-------------|
| `ACS_CONNECTION_STRING` | Azure Communication Services connection string |
| `COGNITIVE_SERVICES_ENDPOINT` | Azure Cognitive Services endpoint (for TTS + STT) |
| `SERVICENOW_INSTANCE` | ServiceNow hostname |
| `SERVICENOW_USERNAME` | ServiceNow API user login |
| `SERVICENOW_PASSWORD` | ServiceNow API user password |
| `MICROSOFT_APP_ID` | Azure Bot Service app registration client ID |
| `MICROSOFT_APP_PASSWORD` | Azure Bot Service app registration client secret |



---

## Deploy to Azure

### Prerequisites
- [Azure CLI](https://learn.microsoft.com/en-us/cli/azure/install-azure-cli) installed
- [Azure Functions Core Tools](https://learn.microsoft.com/en-us/azure/azure-functions/functions-run-local) installed
- An existing Azure Function App created in the portal for each project

### Steps

**1. Log in to Azure**
```bash
az login
```

**2. Deploy the Slack bot**
```bash
cd slack_bot
func azure functionapp publish YOUR_SLACK_BOT_FUNCTION_APP_NAME
```

**3. Deploy the Voice agent**
```bash
cd voice_agent
func azure functionapp publish YOUR_VOICE_AGENT_FUNCTION_APP_NAME
```

**4. Set environment variables in Azure**

Either set them in the Azure Portal under:
`Function App → Configuration → Application Settings`

Or use the CLI:
```bash
az functionapp config appsettings set \
  --name YOUR_FUNCTION_APP_NAME \
  --resource-group YOUR_RESOURCE_GROUP \
  --settings "SERVICENOW_INSTANCE=myco.service-now.com"
```
Repeat for each variable listed above.

---

## How to Use / Test

### Test the Slack bot
- **Mention the bot** in any Slack channel it has been added to: `@BotName how do I reset my VPN?`
- **DM the bot** directly for a private conversation
- **Create a ticket**: `@BotName create ticket my laptop won't connect to WiFi`

### Test the Voice agent
- Call the PSTN number linked to your Azure Communication Services resource
- Speak your issue after the greeting — the bot will respond and hang up

### Test the AI response engine directly (Voice agent)
```bash
curl "https://YOUR_FUNCTION_APP.azurewebsites.net/api/TestAgent?message=how+do+I+reset+my+password"
```

### Test ServiceNow ticket creation directly
```bash
curl -X POST "https://YOUR_FUNCTION_APP.azurewebsites.net/api/CreateServiceNowTicket" \
  -H "Content-Type: application/json" \
  -d '{"short_description": "Test ticket", "description": "Testing from curl", "urgency": "3"}'
```

---

## Docs

Detailed architecture and workflow documentation for both projects is in the `/docs` folder:
- `SlackBot_Architecture_Documentation.docx`
- `VoiceAIAgent_Architecture_Documentation.docx`

---

## Known Limitations

- In-memory state (conversation threads, active Slack threads) resets on Azure cold starts
- The voice agent AI engine currently uses keyword matching — not a live AI model
- Voice calls are single-turn only (one question, one answer, hang up)
- Feedback from Slack is logged but not yet persisted to a database

---

*Internal use only — do not share externally.*
