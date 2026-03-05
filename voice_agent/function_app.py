import azure.functions as func
import logging
import requests
import json
import os
import time
from azure.communication.callautomation import (
    CallAutomationClient,
    PhoneNumberIdentifier
)
from azure.communication.callautomation._models import TextSource

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)

# Global cache
processed_calls = {}

def get_call_automation_client():
    """Initialize Azure Communication Services Call Automation Client"""
    connection_string = os.environ.get("ACS_CONNECTION_STRING")
    if not connection_string:
        raise ValueError("ACS_CONNECTION_STRING environment variable not set")
    return CallAutomationClient.from_connection_string(connection_string)


@app.route(route="CreateServiceNowTicket", methods=["POST"])
def CreateServiceNowTicket(req: func.HttpRequest) -> func.HttpResponse:
    """Creates a ServiceNow incident ticket"""
    try:
        req_body = req.get_json()
        snow_instance = os.environ.get("SERVICENOW_INSTANCE")
        snow_username = os.environ.get("SERVICENOW_USERNAME")
        snow_password = os.environ.get("SERVICENOW_PASSWORD")
        
        if not all([snow_instance, snow_username, snow_password]):
            return func.HttpResponse(
                json.dumps({"success": False, "error": "ServiceNow not configured"}),
                status_code=500,
                mimetype="application/json"
            )
        
        response = requests.post(
            f"https://{snow_instance}/api/now/table/incident",
            auth=(snow_username, snow_password),
            headers={"Content-Type": "application/json"},
            json={
                "short_description": req_body.get("short_description", "Tech Support Issue"),
                "description": req_body.get("description", ""),
                "urgency": req_body.get("urgency", "3"),
                "category": "inquiry"
            },
            timeout=30
        )
        
        if response.status_code == 201:
            ticket_data = response.json()["result"]
            return func.HttpResponse(
                json.dumps({
                    "success": True,
                    "ticket_number": ticket_data["number"],
                    "sys_id": ticket_data["sys_id"]
                }),
                status_code=200,
                mimetype="application/json"
            )
        else:
            return func.HttpResponse(
                json.dumps({"success": False, "error": f"API error: {response.status_code}"}),
                status_code=500,
                mimetype="application/json"
            )
            
    except Exception as e:
        logging.error(f"Error: {str(e)}")
        return func.HttpResponse(
            json.dumps({"success": False, "error": str(e)}),
            status_code=500,
            mimetype="application/json"
        )


@app.route(route="TeamsBot", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def TeamsBot(req: func.HttpRequest) -> func.HttpResponse:
    """Handles Teams messages"""
    try:
        activity = req.get_json()
        activity_type = activity.get('type')
        
        if activity_type == 'message':
            user_message = activity.get('text', '').strip()
            if 'entities' in activity:
                for entity in activity['entities']:
                    if entity.get('type') == 'mention':
                        user_message = user_message.replace(entity.get('text', ''), '').strip()
            
            if not user_message:
                return func.HttpResponse(status_code=200)
            
            response = process_with_ai_agent(user_message)
            
            if any(w in user_message.lower() for w in ['create ticket', 'open ticket']):
                ticket_result = create_ticket(user_message, response)
                if ticket_result.get('success'):
                    response += f"\n\n✅ **Ticket: {ticket_result['ticket_number']}**"
            
            send_teams_message(activity, response)
            return func.HttpResponse(status_code=200)
        
        elif activity_type == 'conversationUpdate':
            members_added = activity.get('membersAdded', [])
            bot_id = activity.get('recipient', {}).get('id')
            for member in members_added:
                if member.get('id') == bot_id:
                    send_teams_message(activity, "👋 **Hello! I'm your Tech Ops Support Agent.**\n\nAsk me about passwords, VPN, software, email, or printers!")
            return func.HttpResponse(status_code=200)
        
        return func.HttpResponse(status_code=200)
    except Exception as e:
        logging.error(f"Teams error: {str(e)}")
        return func.HttpResponse(status_code=500)


@app.route(route="HandleVoiceCall", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def HandleVoiceCall(req: func.HttpRequest) -> func.HttpResponse:
    """Handles incoming voice calls with speech recognition"""
    logging.info('=== Voice call webhook received ===')
    
    try:
        call_data = req.get_json()
        logging.info(f"Raw payload (first 500 chars): {json.dumps(call_data)[:500]}")
        
        # Event Grid validation
        if isinstance(call_data, list) and len(call_data) > 0:
            first_event = call_data[0]
            if first_event.get('eventType') == 'Microsoft.EventGrid.SubscriptionValidationEvent':
                validation_code = first_event.get('data', {}).get('validationCode')
                if validation_code:
                    logging.info(f"✅ Event Grid validation: {validation_code}")
                    return func.HttpResponse(
                        json.dumps({"validationResponse": validation_code}),
                        status_code=200,
                        mimetype="application/json"
                    )
        
        if isinstance(call_data, list):
            if len(call_data) == 0:
                return func.HttpResponse(status_code=200)
            call_data = call_data[0]
        
        event_type = call_data.get('eventType') or call_data.get('type', '')
        event_data = call_data.get('data', {})
        
        logging.info(f"📞 Event type: {event_type}")
        
        hostname = os.environ.get('WEBSITE_HOSTNAME')
        callback_url = f"https://{hostname}/api/HandleVoiceCall"
        
        client = get_call_automation_client()
        
        # ===== INCOMING CALL =====
        if 'IncomingCall' in event_type:
            logging.info("📥 Processing incoming call...")
            
            server_call_id = event_data.get('serverCallId', '')
            
            if server_call_id in processed_calls:
                logging.warning(f"⚠️ Duplicate call, ignoring")
                return func.HttpResponse(status_code=200)
            
            try:
                incoming_call_context = event_data.get('incomingCallContext')
                caller = event_data.get('from', {})
                
                logging.info(f"Caller: {caller.get('phoneNumber', {}).get('value', 'Unknown')}")
                
                if not incoming_call_context:
                    logging.error("❌ No incoming call context")
                    return func.HttpResponse(status_code=400)
                
                # Get Cognitive Services endpoint
                cognitive_services_endpoint = os.environ.get("COGNITIVE_SERVICES_ENDPOINT")
                
                if not cognitive_services_endpoint:
                    logging.error("❌ COGNITIVE_SERVICES_ENDPOINT not configured!")
                    return func.HttpResponse(status_code=500)
                
                logging.info(f"🧠 Cognitive Services: {cognitive_services_endpoint}")
                logging.info("📞 Answering call...")
                
                # Answer with cognitive services endpoint
                answer_call_result = client.answer_call(
                    incoming_call_context=incoming_call_context,
                    callback_url=callback_url,
                    cognitive_services_endpoint=cognitive_services_endpoint
                )
                
                call_connection_id = answer_call_result.call_connection_id
                logging.info(f"✅ Call answered! ID: {call_connection_id}")
                
                processed_calls[server_call_id] = {
                    'connection_id': call_connection_id,
                    'timestamp': time.time()
                }
                
                cleanup_old_calls()
                
                return func.HttpResponse(status_code=200)
                
            except Exception as e:
                logging.error(f"❌ Error: {str(e)}")
                import traceback
                traceback.print_exc()
                return func.HttpResponse(status_code=500)
        
        # ===== CALL CONNECTED =====
        elif 'CallConnected' in event_type:
            logging.info("✅ Call connected")
            
            call_connection_id = event_data.get('callConnectionId')
            
            if not call_connection_id:
                return func.HttpResponse(status_code=400)
            
            try:
                call_connection = client.get_call_connection(call_connection_id)
                call_properties = call_connection.get_call_properties()
                
                caller_phone = extract_caller_phone(call_properties)
                
                if not caller_phone:
                    logging.error("❌ No caller phone")
                    play_source = TextSource(
                        text="Technical difficulties. Please call back.",
                        voice_name="en-US-JennyNeural"
                    )
                    call_connection.play_media_to_all(
                        play_source=play_source,
                        operation_context="technicalError"
                    )
                    return func.HttpResponse(status_code=200)
                
                logging.info(f"📱 Caller: {caller_phone}")
                
                greeting_text = "Hello! I'm your tech support agent. Please tell me how I can help you today."
                play_source = TextSource(text=greeting_text, voice_name="en-US-JennyNeural")
                
                target_participant = PhoneNumberIdentifier(caller_phone)
                
                logging.info("🎤 Starting speech recognition...")
                
                call_connection.start_recognizing_media(
                    input_type="speech",
                    target_participant=target_participant,
                    play_prompt=play_source,
                    end_silence_timeout=2,
                    operation_context="getUserInput"
                )
                
                logging.info("✅ Greeting & recognition started!")
                
                return func.HttpResponse(status_code=200)
                
            except Exception as e:
                logging.error(f"❌ Error: {str(e)}")
                import traceback
                traceback.print_exc()
                return func.HttpResponse(status_code=500)
        
        # ===== RECOGNIZE COMPLETED =====
        elif 'RecognizeCompleted' in event_type:
            logging.info("🎤 Speech recognized")
            
            call_connection_id = event_data.get('callConnectionId')
            recognize_result = event_data.get('recognitionResult', {})
            speech_text = recognize_result.get('speech', '')
            
            logging.info(f"📝 Speech: '{speech_text}'")
            
            if not call_connection_id:
                return func.HttpResponse(status_code=400)
            
            if speech_text:
                agent_response = process_with_ai_agent(speech_text)
                logging.info(f"🤖 Response: {agent_response[:100]}...")
                
                call_connection = client.get_call_connection(call_connection_id)
                play_source = TextSource(text=agent_response, voice_name="en-US-JennyNeural")
                
                call_connection.play_media_to_all(
                    play_source=play_source,
                    operation_context="playResponse"
                )
            else:
                call_connection = client.get_call_connection(call_connection_id)
                play_source = TextSource(
                    text="I didn't catch that. Please try again.",
                    voice_name="en-US-JennyNeural"
                )
                call_connection.play_media_to_all(
                    play_source=play_source,
                    operation_context="noSpeech"
                )
            
            return func.HttpResponse(status_code=200)
        
        # ===== PLAY COMPLETED =====
        elif 'PlayCompleted' in event_type:
            call_connection_id = event_data.get('callConnectionId')
            operation_context = event_data.get('operationContext', '')
            
            if operation_context in ['playResponse', 'noSpeech', 'technicalError', 'recognitionFailed']:
                logging.info("📞 Hanging up...")
                
                if call_connection_id:
                    call_connection = client.get_call_connection(call_connection_id)
                    call_connection.hang_up(is_for_everyone=True)
                    logging.info("✅ Call ended")
            
            return func.HttpResponse(status_code=200)
        
        # ===== RECOGNIZE FAILED =====
        elif 'RecognizeFailed' in event_type:
            logging.error("❌ Recognition failed")
            
            call_connection_id = event_data.get('callConnectionId')
            
            if call_connection_id:
                call_connection = client.get_call_connection(call_connection_id)
                play_source = TextSource(
                    text="I'm having trouble hearing you. Please call back.",
                    voice_name="en-US-JennyNeural"
                )
                call_connection.play_media_to_all(
                    play_source=play_source,
                    operation_context="recognitionFailed"
                )
            
            return func.HttpResponse(status_code=200)
        
        # ===== ANSWER FAILED =====
        elif 'AnswerFailed' in event_type:
            result_info = event_data.get('resultInformation', {})
            logging.error(f"❌ Answer failed: {result_info}")
            return func.HttpResponse(status_code=200)
        
        # ===== CALL DISCONNECTED =====
        elif 'CallDisconnected' in event_type:
            logging.info("📞 Call disconnected")
            return func.HttpResponse(status_code=200)
        
        else:
            logging.info(f"ℹ️ Unhandled: {event_type}")
            return func.HttpResponse(status_code=200)
        
    except Exception as e:
        logging.error(f"❌ Error: {str(e)}")
        import traceback
        traceback.print_exc()
        return func.HttpResponse(status_code=500)


@app.route(route="TestAgent", methods=["GET", "POST"], auth_level=func.AuthLevel.ANONYMOUS)
def TestAgent(req: func.HttpRequest) -> func.HttpResponse:
    """Test endpoint"""
    try:
        message = req.params.get('message', "How do I reset my password?")
        response = process_with_ai_agent(message)
        return func.HttpResponse(
            json.dumps({
                "success": True,
                "user_message": message,
                "agent_response": response
            }),
            mimetype="application/json"
        )
    except Exception as e:
        return func.HttpResponse(
            json.dumps({"success": False, "error": str(e)}),
            status_code=500,
            mimetype="application/json"
        )


def extract_caller_phone(call_properties):
    """Extract caller phone number"""
    caller_phone = None
    
    if hasattr(call_properties, 'source') and call_properties.source:
        if hasattr(call_properties.source, 'phone_number'):
            caller_phone = call_properties.source.phone_number.value
        elif hasattr(call_properties.source, 'raw_id'):
            raw_id = call_properties.source.raw_id
            if raw_id and ':+' in raw_id:
                caller_phone = raw_id.split(':')[1]
    
    return caller_phone


def cleanup_old_calls():
    """Remove old call records"""
    current_time = time.time()
    to_remove = [call_id for call_id, info in processed_calls.items() 
                 if current_time - info['timestamp'] > 300]
    
    for call_id in to_remove:
        del processed_calls[call_id]


def send_teams_message(activity, message):
    """Send message to Teams"""
    try:
        app_id = os.environ.get("MICROSOFT_APP_ID")
        app_password = os.environ.get("MICROSOFT_APP_PASSWORD")
        if not app_id or not app_password:
            return
        
        token_response = requests.post(
            "https://login.microsoftonline.com/botframework.com/oauth2/v2.0/token",
            data={
                "grant_type": "client_credentials",
                "client_id": app_id,
                "client_secret": app_password,
                "scope": "https://api.botframework.com/.default"
            },
            timeout=10
        )
        
        if token_response.status_code != 200:
            return
        
        token = token_response.json()["access_token"]
        service_url = activity.get('serviceUrl')
        conversation_id = activity.get('conversation', {}).get('id')
        activity_id = activity.get('id')
        
        requests.post(
            f"{service_url}v3/conversations/{conversation_id}/activities/{activity_id}",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={
                "type": "message",
                "text": message,
                "from": activity.get("recipient"),
                "conversation": activity.get("conversation"),
                "recipient": activity.get("from"),
                "replyToId": activity_id
            },
            timeout=10
        )
    except Exception as e:
        logging.error(f"Send error: {str(e)}")


def create_ticket(user_message, ai_response):
    """Create ServiceNow ticket"""
    try:
        urgency = "1" if any(w in user_message.lower() for w in ['urgent', 'critical', 'emergency']) else "3"
        snow_instance = os.environ.get("SERVICENOW_INSTANCE")
        snow_username = os.environ.get("SERVICENOW_USERNAME")
        snow_password = os.environ.get("SERVICENOW_PASSWORD")
        
        if not all([snow_instance, snow_username, snow_password]):
            return {"success": False}
        
        response = requests.post(
            f"https://{snow_instance}/api/now/table/incident",
            auth=(snow_username, snow_password),
            headers={"Content-Type": "application/json"},
            json={
                "short_description": user_message[:160],
                "description": f"Issue: {user_message}\nResponse: {ai_response}",
                "urgency": urgency,
                "category": "inquiry"
            },
            timeout=30
        )
        
        if response.status_code == 201:
            return {"success": True, "ticket_number": response.json()["result"]["number"]}
        return {"success": False}
    except Exception as e:
        return {"success": False}


def process_with_ai_agent(user_message):
    """Process user message"""
    try:
        responses = {
            "password": "To reset your password: Go to portal.office.com, click Forgot Password, and follow the email or text prompts.",
            "vpn": "To connect to VPN: Open your VPN client, enter credentials, and click Connect.",
            "email": "For email issues: Check internet, verify password, restart Outlook.",
            "printer": "For printer issues: Check power, paper, ink, restart printer.",
            "software": "For software: Check admin rights, download from portal, run as administrator."
        }
        
        user_lower = user_message.lower()
        for keyword, response in responses.items():
            if keyword in user_lower:
                return response
        
        return "I can help with passwords, VPN, email, printers, and software. What do you need?"
        
    except Exception as e:
        logging.error(f"AI error: {str(e)}")
        return "Technical difficulties. Contact IT support."