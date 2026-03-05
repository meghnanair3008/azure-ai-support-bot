import azure.functions as func
import json
import os
import logging
import requests
from azure.ai.projects import AIProjectClient
from azure.identity import DefaultAzureCredential
from azure.ai.agents.models import ListSortOrder

app = func.FunctionApp()

# In-memory storage for conversation threads (per conversation_id)
conversation_threads = {}

# In-memory storage to track processed Slack event IDs (prevents duplicates)
processed_event_ids = set()

# In-memory storage to track active Slack threads where bot is participating
active_slack_threads = set()

# In-memory storage to track messages for feedback (message_ts -> question/answer pair)
message_context = {}


def create_servicenow_incident(short_description, user_name="", detailed_description=""):
    """
    Create an incident in ServiceNow and return the incident number and URL
    """
    try:
        servicenow_instance = os.environ.get("SERVICENOW_INSTANCE", "")
        servicenow_username = os.environ.get("SERVICENOW_USERNAME", "")
        servicenow_password = os.environ.get("SERVICENOW_PASSWORD", "")

        if not all([servicenow_instance, servicenow_username, servicenow_password]):
            logging.error("ServiceNow credentials not configured")
            return None

        servicenow_url = f"https://{servicenow_instance}/api/now/table/incident"
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json"
        }
        auth = (servicenow_username, servicenow_password)

        # Prepare incident payload
        incident_payload = {
            "short_description": short_description,
            "description": detailed_description or f"Incident reported from Slack by {user_name}: {short_description}",
            "urgency": "3",  # 1=High, 2=Medium, 3=Low
            "impact": "3"  # 1=High, 2=Medium, 3=Low
        }

        logging.info(f"Creating ServiceNow incident: {short_description}")

        response = requests.post(
            servicenow_url,
            headers=headers,
            auth=auth,
            data=json.dumps(incident_payload),
            timeout=10
        )

        response.raise_for_status()

        incident_data = response.json()
        incident_number = incident_data["result"]["number"]
        incident_sys_id = incident_data["result"]["sys_id"]

        # Construct incident URL
        incident_url = f"https://{servicenow_instance}/nav_to.do?uri=incident.do?sys_id={incident_sys_id}"

        logging.info(f"ServiceNow incident created: {incident_number}")

        return {
            "number": incident_number,
            "url": incident_url,
            "sys_id": incident_sys_id
        }

    except requests.exceptions.RequestException as e:
        logging.error(f"Error creating ServiceNow incident: {str(e)}")
        if hasattr(e, 'response') and e.response is not None:
            logging.error(f"ServiceNow response: {e.response.text}")
        return None
    except Exception as e:
        logging.error(f"Unexpected error creating incident: {str(e)}")
        return None


def detect_ticket_request(message):
    """
    Detect if the user is requesting to create a ticket
    Returns (is_ticket_request, ticket_description)
    """
    message_lower = message.lower()

    # Keywords that indicate ticket creation
    ticket_keywords = [
        "create ticket",
        "open ticket",
        "create incident",
        "open incident",
        "raise ticket",
        "log ticket",
        "report issue",
        "create a ticket",
        "open a ticket",
        "file a ticket",
        "submit ticket"
    ]

    for keyword in ticket_keywords:
        if keyword in message_lower:
            # Extract description after the keyword
            parts = message.split(keyword, 1)
            if len(parts) > 1:
                description = parts[1].strip()
                if description:
                    return True, description
                else:
                    return True, "User requested ticket creation"
            return True, message

    return False, None


@app.route(route="messages", methods=["POST"])
def bot_handler(req: func.HttpRequest) -> func.HttpResponse:
    try:
        logging.info("=== Function called ===")

        activity = req.get_json()
        logging.info(f"Channel: {activity.get('channelId')}")

        # Process Slack events
        if activity.get('channelId') == 'slack':
            channel_data = activity.get('channelData', {})
            slack_message = channel_data.get('SlackMessage', {})
            event_data = slack_message.get('event', {})
            event_type = event_data.get('type', '')

            logging.info(f"Slack event type: {event_type}")

            # Get message identifiers
            channel_id = event_data.get('channel', '')
            message_ts = event_data.get('ts', '')

            # IMPROVED DEDUPLICATION: Use channel + timestamp instead of event_id
            message_key = f"{channel_id}:{message_ts}"

            if message_key:
                if message_key in processed_event_ids:
                    logging.info(f"Duplicate message detected: {message_key}. Skipping.")
                    return func.HttpResponse(status_code=200)
                else:
                    processed_event_ids.add(message_key)
                    logging.info(f"Processing new message: {message_key}")

                    if len(processed_event_ids) > 100:
                        processed_event_ids.pop()

            # Get thread info
            thread_ts = event_data.get('thread_ts', '')

            # Create thread identifier
            thread_id = f"{channel_id}:{thread_ts}" if thread_ts else f"{channel_id}:{message_ts}"

            logging.info(f"Thread ID: {thread_id}")
            logging.info(f"Active threads: {active_slack_threads}")

            # Decide if we should process this message
            should_process = False

            if event_type == 'app_mention':
                # Always process mentions
                should_process = True
                # Add this thread to active threads
                active_slack_threads.add(thread_id)
                logging.info(f"Bot mentioned - added thread {thread_id} to active threads")

            elif event_type == 'message':
                # Check if this is a DM (channel starts with 'D')
                if channel_id.startswith('D'):
                    # Always process DM messages
                    should_process = True
                    logging.info(f"DM message - processing")
                # Check if this message is in an active thread
                elif thread_id in active_slack_threads:
                    should_process = True
                    logging.info(f"Message in active thread {thread_id} - processing")
                else:
                    logging.info(f"Message not in active thread - ignoring")

            if not should_process:
                logging.info(f"Not processing event type: {event_type}")
                return func.HttpResponse(status_code=200)

        user_message = activity.get('text', '')

        if not user_message:
            logging.info("No user message found, returning")
            return func.HttpResponse(status_code=200)

        # REMOVE bot mention from message before sending to AI agent
        user_message_clean = user_message
        if activity.get('channelId') == 'slack':
            entities = activity.get('entities', [])
            for entity in entities:
                if entity.get('type') == 'mention':
                    mention_text = entity.get('text', '')
                    if mention_text and user_message.startswith(mention_text):
                        user_message_clean = user_message[len(mention_text):].strip()
                        break

        logging.info(f"User message (original): {user_message}")
        logging.info(f"User message (cleaned): {user_message_clean}")

        # ===== SERVICENOW INTEGRATION: Check if user wants to create a ticket =====
        is_ticket_request, ticket_description = detect_ticket_request(user_message_clean)

        if is_ticket_request:
            logging.info(f"Ticket creation requested: {ticket_description}")

            # Get user name from activity
            user_name = activity.get('from', {}).get('name', 'Unknown User')

            # Create ServiceNow incident
            incident = create_servicenow_incident(
                short_description=ticket_description[:160],  # ServiceNow field limit
                user_name=user_name,
                detailed_description=user_message_clean
            )

            if incident:
                # Success response with ticket details
                ai_response = f"✅ **Ticket Created Successfully!**\n\n" \
                              f"**Ticket Number:** {incident['number']}\n" \
                              f"**Status:** Open\n" \
                              f"**View Ticket:** {incident['url']}\n\n" \
                              f"Your issue has been logged and our support team will review it shortly."
                logging.info(f"ServiceNow ticket created: {incident['number']}")
            else:
                # Error response
                ai_response = "❌ Sorry, I encountered an error while creating the ticket in ServiceNow. " \
                              "Please try again or contact support directly."
                logging.error("Failed to create ServiceNow ticket")
        else:
            # ===== NORMAL FLOW: Route to AI Foundry Agent =====
            # Get conversation ID for thread persistence
            conversation_id = activity.get('conversation', {}).get('id', '')

            if activity.get('channelId') == 'slack':
                channel_data = activity.get('channelData', {})
                slack_message = channel_data.get('SlackMessage', {})
                event_data = slack_message.get('event', {})

                channel_id = event_data.get('channel', '')

                # For DMs, use just channel_id (all messages in DM are one conversation)
                # For channels, use channel_id:thread_ts (separate threads per channel)
                if channel_id.startswith('D'):
                    conversation_id = channel_id
                    logging.info(f"Using DM conversation ID: {conversation_id}")
                else:
                    # Use thread_ts if available, otherwise use message ts (for new threads)
                    thread_ts = event_data.get('thread_ts', event_data.get('ts', ''))
                    conversation_id = f"{channel_id}:{thread_ts}"
                    logging.info(f"Using Slack-based conversation ID: {conversation_id}")

            # Call AI Foundry Agent with CLEANED message
            ai_response = call_ai_foundry_agent(user_message_clean, conversation_id)
            logging.info(f"AI response: {ai_response}")

        # Send response with feedback option (works for both ServiceNow and AI responses)
        handled_directly = send_reply(activity, ai_response, user_message_clean)

        if handled_directly:
            logging.info("Response handled directly via Slack API")
        else:
            logging.info("Response sent via Bot Service")

        return func.HttpResponse(status_code=200)

    except Exception as e:
        logging.error(f"ERROR: {str(e)}")
        import traceback
        logging.error(f"Traceback: {traceback.format_exc()}")
        return func.HttpResponse(status_code=200)


@app.route(route="interactivity", methods=["POST"])
def handle_interactivity(req: func.HttpRequest) -> func.HttpResponse:
    """Handle Slack interactive components (feedback dropdown)"""
    try:
        logging.info("=== Interactivity handler called ===")

        # Slack sends the payload as form data
        payload_str = req.form.get('payload')
        if not payload_str:
            logging.error("No payload in request")
            return func.HttpResponse(status_code=200)

        payload = json.loads(payload_str)
        logging.info(f"Payload type: {payload.get('type')}")

        # Handle block actions (dropdown selection)
        if payload.get('type') == 'block_actions':
            user = payload.get('user', {})
            user_id = user.get('id', '')
            user_name = user.get('username', '')

            actions = payload.get('actions', [])
            if not actions:
                return func.HttpResponse(status_code=200)

            action = actions[0]
            feedback_value = action.get('selected_option', {}).get('value', '')
            feedback_text = action.get('selected_option', {}).get('text', {}).get('text', '')

            # Get message context
            message_ts = payload.get('message', {}).get('ts', '')
            channel_id = payload.get('channel', {}).get('id', '')

            context_key = f"{channel_id}:{message_ts}"
            context = message_context.get(context_key, {})

            # Log the feedback
            logging.info(f"=== FEEDBACK RECEIVED ===")
            logging.info(f"User: {user_name} ({user_id})")
            logging.info(f"Channel: {channel_id}")
            logging.info(f"Message TS: {message_ts}")
            logging.info(f"Question: {context.get('question', 'N/A')}")
            logging.info(f"Answer: {context.get('answer', 'N/A')[:100]}...")
            logging.info(f"Feedback: {feedback_text} ({feedback_value})")
            logging.info(f"========================")

            # TODO: Store feedback in Azure Table Storage or database
            # For now, we're just logging it

            # Send acknowledgment back to user
            response_url = payload.get('response_url')
            if response_url:
                ack_message = {
                    "text": f"Thank you for your feedback: _{feedback_text}_",
                    "replace_original": False
                }
                requests.post(response_url, json=ack_message)

        return func.HttpResponse(status_code=200)

    except Exception as e:
        logging.error(f"ERROR in interactivity handler: {str(e)}")
        import traceback
        logging.error(f"Traceback: {traceback.format_exc()}")
        return func.HttpResponse(status_code=200)


def send_reply(activity, reply_text, user_question):
    """
    Send reply to the appropriate channel with feedback option.
    Returns True if handled directly (Slack API), False if sent via Bot Service.
    """
    channel_id = activity.get('channelId')

    # For Slack channels, post directly to Slack API with Block Kit
    if channel_id == "slack":
        channel_data = activity.get('channelData', {})
        slack_message = channel_data.get('SlackMessage', {})

        # Get Slack API token, channel ID, and timestamp
        slack_token = channel_data.get('ApiToken', '')
        event_data = slack_message.get('event', {})
        slack_channel_id = event_data.get('channel', '')
        slack_ts = event_data.get('ts', '')

        # For threaded messages, use thread_ts, otherwise use ts
        thread_ts = event_data.get('thread_ts', slack_ts)

        logging.info(f"Slack Channel ID: {slack_channel_id}")
        logging.info(f"Slack TS: {slack_ts}")
        logging.info(f"Slack Thread TS: {thread_ts}")
        logging.info(f"Slack Token present: {bool(slack_token)}")

        # Post directly to Slack with Block Kit for channels (C) OR DMs (D)
        if (slack_channel_id.startswith('C') or slack_channel_id.startswith('D')) and slack_token and thread_ts:
            logging.info(f"Posting directly to Slack API with Block Kit")

            slack_url = "https://slack.com/api/chat.postMessage"
            slack_headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {slack_token}"
            }

            # Build Block Kit message with feedback dropdown (NOW WITH 6 OPTIONS)
            blocks = [
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": reply_text
                    }
                },
                {
                    "type": "divider"
                },
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": "*Give feedback (if any):*"
                    }
                },
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "static_select",
                            "placeholder": {
                                "type": "plain_text",
                                "text": "Select feedback"
                            },
                            "options": [
                                {
                                    "text": {
                                        "type": "plain_text",
                                        "text": "Answer is helpful to take next steps"
                                    },
                                    "value": "helpful"
                                },
                                {
                                    "text": {
                                        "type": "plain_text",
                                        "text": "Answer is inaccurate"
                                    },
                                    "value": "inaccurate"
                                },
                                {
                                    "text": {
                                        "type": "plain_text",
                                        "text": "Answer is okay but not helpful"
                                    },
                                    "value": "not_helpful"
                                },
                                {
                                    "text": {
                                        "type": "plain_text",
                                        "text": "Insufficient sources to form an answer"
                                    },
                                    "value": "insufficient_sources"
                                },
                                {
                                    "text": {
                                        "type": "plain_text",
                                        "text": "Sources are inaccurate"
                                    },
                                    "value": "sources_inaccurate"
                                },
                                {
                                    "text": {
                                        "type": "plain_text",
                                        "text": "Answer should have been given"
                                    },
                                    "value": "should_have_answered"
                                }
                            ],
                            "action_id": "feedback_select"
                        }
                    ]
                }
            ]

            slack_payload = {
                "channel": slack_channel_id,
                "blocks": blocks,
                "text": reply_text  # Fallback text for notifications
            }

            # For channels: ALWAYS add thread_ts to reply in thread
            # For DMs: Only add thread_ts if replying to an existing thread
            if slack_channel_id.startswith('C'):
                # Always add thread_ts for channels
                slack_payload["thread_ts"] = thread_ts
                logging.info(f"Channel message - adding thread_ts: {thread_ts}")
            elif slack_channel_id.startswith('D') and thread_ts != slack_ts:
                # For DMs, only add if in an existing thread
                slack_payload["thread_ts"] = thread_ts
                logging.info(f"DM thread message - adding thread_ts: {thread_ts}")
            else:
                logging.info(f"DM main conversation - no thread_ts added")

            logging.info(f"Slack payload: {json.dumps(slack_payload)}")
            slack_response = requests.post(slack_url, headers=slack_headers, json=slack_payload)
            logging.info(f"Slack API response status: {slack_response.status_code}")

            response_data = slack_response.json()
            logging.info(f"Slack API response: {json.dumps(response_data)}")

            # Store message context for feedback tracking
            if response_data.get('ok'):
                message_ts = response_data.get('ts', '')
                context_key = f"{slack_channel_id}:{message_ts}"
                message_context[context_key] = {
                    'question': user_question,
                    'answer': reply_text
                }
                logging.info(f"Stored context for message: {context_key}")

                # Clean up old contexts (keep only last 50)
                if len(message_context) > 50:
                    oldest_key = next(iter(message_context))
                    message_context.pop(oldest_key)

            # Return True - we handled it directly
            return True

    # For all other cases, use Bot Service
    send_via_bot_service(activity, reply_text)
    return False


def send_via_bot_service(activity, reply_text):
    """Send reply via Bot Service"""
    service_url = activity.get('serviceUrl')
    conversation_id = activity.get('conversation', {}).get('id')

    # Get Bot credentials
    app_id = os.environ.get("MICROSOFT_APP_ID", "")
    app_password = os.environ.get("MICROSOFT_APP_PASSWORD", "")

    logging.info(f"App ID present: {bool(app_id)}")
    logging.info(f"App Password present: {bool(app_password)}")

    reply_activity = {
        "type": "message",
        "text": reply_text,
        "from": activity.get('recipient'),
        "recipient": activity.get('from'),
        "conversation": activity.get('conversation')
    }

    url = f"{service_url}v3/conversations/{conversation_id}/activities"

    headers = {
        "Content-Type": "application/json"
    }

    # If app credentials exist, get token
    if app_id and app_password:
        logging.info("Getting bot token...")
        token = get_bot_token(app_id, app_password)
        if token:
            headers["Authorization"] = f"Bearer {token}"
            logging.info("Token acquired successfully")
        else:
            logging.error("Failed to get token")

    logging.info(f"Posting reply to Bot Service: {url}")
    response = requests.post(url, json=reply_activity, headers=headers)
    logging.info(f"Reply status: {response.status_code}")
    logging.info(f"Reply response: {response.text}")


def get_bot_token(app_id, app_password):
    tenant_id = os.environ.get("MICROSOFT_APP_TENANT_ID", "botframework.com")
    url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    data = {
        "grant_type": "client_credentials",
        "client_id": app_id,
        "client_secret": app_password,
        "scope": "https://api.botframework.com/.default"
    }
    logging.info(f"Requesting token for App ID: {app_id[:8]}... from tenant: {tenant_id}")
    response = requests.post(url, data=data)
    logging.info(f"Token response status: {response.status_code}")

    if response.status_code == 200:
        return response.json().get("access_token")
    else:
        logging.error(f"Token acquisition failed: {response.text}")
        return None


def call_ai_foundry_agent(message, conversation_id):
    endpoint = os.environ["AI_FOUNDRY_ENDPOINT"]
    agent_id = os.environ["AI_FOUNDRY_AGENT_ID"]

    project = AIProjectClient(
        credential=DefaultAzureCredential(),
        endpoint=endpoint
    )

    # Reuse thread for same conversation to maintain context
    if conversation_id in conversation_threads:
        thread_id = conversation_threads[conversation_id]
        logging.info(f"Reusing existing thread: {thread_id}")
    else:
        # Create new thread for new conversation
        thread = project.agents.threads.create()
        thread_id = thread.id
        conversation_threads[conversation_id] = thread_id
        logging.info(f"Created new thread: {thread_id}")

    # Add user message to thread
    project.agents.messages.create(
        thread_id=thread_id,
        role="user",
        content=message
    )

    # Run agent on this thread
    run = project.agents.runs.create_and_process(
        thread_id=thread_id,
        agent_id=agent_id
    )

    if run.status == "failed":
        return f"Agent failed: {run.last_error}"

    # Get all messages in thread and return only the latest assistant message
    messages = project.agents.messages.list(
        thread_id=thread_id,
        order=ListSortOrder.DESCENDING
    )

    # Return the most recent assistant message
    for msg in messages:
        if msg.role == "assistant" and msg.text_messages:
            return msg.text_messages[0].text.value

    return "No response from agent"