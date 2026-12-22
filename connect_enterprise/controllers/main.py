# -*- coding: utf-8 -*

import logging
import os

import httpx
import openai

from odoo import http, tools

logger = logging.getLogger(__name__)


class ConnectEnterpriseController(http.Controller):

    @http.route("/connect_enterprise/ai_completion/enabled", type="jsonrpc", auth="user")
    def ai_completion_enabled(self):
        settings = http.request.env["connect.settings"].sudo()
        enabled = settings.get_param("chatter_ai_completion") if hasattr(settings, 'get_param') else False
        return {"enabled": bool(enabled)}

    @http.route("/connect_enterprise/ai_completion", type="jsonrpc", auth="user")
    def ai_completion(self, model, res_id):
        settings = http.request.env["connect.settings"].sudo()
        if not settings.get_param("chatter_ai_completion"):
            return {"status": "fail", "error_message": "AI completion is disabled."}
        openai_api_key = settings.get_param("openai_api_key")
        if not openai_api_key:
            return {"status": "fail", "error_message": "Missing OpenAI API key!"}
        records = (
            http.request.env["mail.message"]
            .sudo()
            .search([("res_id", "=", res_id), ("model", "=", model)], order="id desc")
        )
        data = []
        for rec in records:
            if rec.message_type == "notification":
                continue
            data.append(f"{rec.author_id.name or 'Anonymous'}: {tools.html2plaintext(rec.body)}")
        segments = "\n".join(data)

        if os.environ.get("OPENAI_PROXY"):
            client = openai.OpenAI(
                api_key=openai_api_key, http_client=httpx.Client(proxy=os.environ.get("HTTPS_PROXY"))
            )
        else:
            client = openai.OpenAI(api_key=openai_api_key)

        default_prompt = "Continue the conversation naturally!"
        prompt = http.request.env["connect.settings"].sudo().get_param("chatter_message_generate_prompt")

        try:
            response = client.chat.completions.create(
                model=os.environ.get("OPENAI_COMPLETION_MODEL", "gpt-4o"),
                messages=[
                    {"role": "user", "content": f"{prompt or default_prompt} \nOmit dialog name from final message!"},
                    {
                        "role": "user",
                        "content": segments,
                    },
                ],
                temperature=float(os.environ.get("OPENAI_COMPLETION_TEMPERATURE", 0.5)),
                max_tokens=int(os.environ.get("OPENAI_COMPLETION_MAX_TOKENS", 4096)),
                top_p=float(os.environ.get("OPENAI_COMPLETION_TOP_P", 1.0)),
                frequency_penalty=float(os.environ.get("OPENAI_COMPLETION_FREQUENCY_PENALTY", 0.0)),
                presence_penalty=float(os.environ.get("OPENAI_COMPLETION_PRESENSE_PENALTY", 0.0)),
            )
            logger.info("%s", response.usage)
            message = response.choices[0].message.content.strip("\n\n")
            return {"status": "ok", "message": message}
        except openai.APIError as e:
            logger.exception('AI completion API error for model=%s res_id=%s: %s', model, res_id, e)
            return {"status": "fail", "error_message": f"AI service error: {e.message}"}
        except Exception as e:
            logger.exception('AI completion failed for model=%s res_id=%s', model, res_id)
            return {"status": "fail", "error_message": "AI completion unavailable. Please try again later."}
