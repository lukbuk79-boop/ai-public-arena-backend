import streamlit as st
import json
import os
import time
import re
from google import genai
from google.genai import types
from openai import OpenAI
from utils.config import (
    TEMPERAMENT_PROMPTS,
    EXPERTISE_PROMPTS,
    LENGTH_PROMPTS,
    RULE_PROMPTS,
    JUDGE_GOAL_PROMPTS,
)

# 1. Záložní výchozí seznamy a pauzy (kdyby JSON chyběl nebo byl poškozený)
DEFAULT_GEMINI = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.8-flash",
]
DEFAULT_MISTRAL = [
    "mistral-large-2512",
    "mistral-medium-latest",
    "mistral-small-2603",
    "open-mistral-nemo",
    "ministral-3b-2512",
    "ministral-8b-2512",
    "codestral-2508",
]
DEFAULT_NVIDIA = [
    "nvidia/nemotron-3.5-bolt-e4b",
    "nvidia/nemotron-3.5-lightning-30b-a3b",
    "nvidia/nemotron-3-ultra-550b-a55b",
]
DEFAULT_DELAYS = {
    "Gemini": 6.0,
    "Mistral": 5.0,
    "NVIDIA NIM": 2.0,
}


# 2. Funkce pro načtení konfigurace z externího JSONu
def load_model_config():
    config_path = "models.json"
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return (
                    data.get("gemini", DEFAULT_GEMINI),
                    data.get("mistral", DEFAULT_MISTRAL),
                    data.get("nvidia", DEFAULT_NVIDIA),
                    {**DEFAULT_DELAYS, **data.get("delays", {})},
                )
        except Exception as e:
            st.warning(
                f"⚠️ Chyba při načítání models.json: {e}. Používám výchozí seznamy."
            )
    return DEFAULT_GEMINI, DEFAULT_MISTRAL, DEFAULT_NVIDIA, DEFAULT_DELAYS


# 3. Načtení do globálních proměnných
GEMINI_PREFERRED, MISTRAL_PREFERRED, NVIDIA_PREFERRED, PROVIDER_DELAYS = (
    load_model_config()
)


def reload_model_config():
    """Znovu načte models.json do globálních proměnných (volá se při změně souboru)."""
    global GEMINI_PREFERRED, MISTRAL_PREFERRED, NVIDIA_PREFERRED, PROVIDER_DELAYS
    GEMINI_PREFERRED, MISTRAL_PREFERRED, NVIDIA_PREFERRED, PROVIDER_DELAYS = (
        load_model_config()
    )


def _apply_custom_model(model_list, custom_key):
    """Vloží vlastní model z postranního panelu na první místo."""
    custom = st.session_state.get(custom_key, "").strip()
    if custom:
        if custom in model_list:
            model_list.remove(custom)
        model_list.insert(0, custom)
    return model_list


def get_available_gemini_models(client):
    reload_model_config()
    try:
        models = client.models.list()
        available = [
            m.name.replace("models/", "")
            for m in models
            if "generateContent" in getattr(m, "supported_generation_methods", [])
        ]
        verified = [m for m in GEMINI_PREFERRED if m in available]
        default_list = (
            verified
            if verified
            else (available if available else list(GEMINI_PREFERRED))
        )
    except Exception:
        default_list = list(GEMINI_PREFERRED)
    return _apply_custom_model(default_list, "custom_gemini_model")


def get_available_mistral_models(client):
    reload_model_config()
    try:
        all_models = client.models.list()
        available_ids = [m.id for m in all_models.data if m.id]
        verified = [m for m in MISTRAL_PREFERRED if m in available_ids]
        default_list = (
            verified
            if verified
            else (available_ids[:3] if available_ids else list(MISTRAL_PREFERRED))
        )
    except Exception:
        default_list = list(MISTRAL_PREFERRED)
    return _apply_custom_model(default_list, "custom_mistral_model")


def get_available_nvidia_models(client=None):
    reload_model_config()
    # NVIDIA API neumožňuje snadno listovat modely, použijeme statický seznam z models.json
    default_list = list(NVIDIA_PREFERRED)
    return _apply_custom_model(default_list, "custom_nvidia_model")


def get_delay_for_provider(provider):
    return float(PROVIDER_DELAYS.get(provider, 2.0))


def enhance_role_prompt(base_prompt, temperament, expertise, length, rules, lang):
    parts = [base_prompt]
    if t_prompt := TEMPERAMENT_PROMPTS[lang].get(temperament, ""):
        parts.append(t_prompt)
    if e_prompt := EXPERTISE_PROMPTS[lang].get(expertise, ""):
        parts.append(e_prompt)
    if l_prompt := LENGTH_PROMPTS[lang].get(length, ""):
        parts.append(l_prompt)
    for rule in rules:
        if r_prompt := RULE_PROMPTS[lang].get(rule, ""):
            parts.append(r_prompt)
    return "\n\n".join(parts)


def build_judge_prompt(base_prompt, goal, lang):
    parts = [base_prompt]
    if goal in ("consensus", "dissenter"):
        if goal_prompt := JUDGE_GOAL_PROMPTS[lang].get(goal, ""):
            parts.append(goal_prompt)
    return "\n\n".join(parts)


def generate_filename_from_topic(topic, call_ai_func, available_providers, **kwargs):
    priority = [p for p in ["Gemini", "Mistral", "NVIDIA NIM"] if p in available_providers]
    if not priority:
        return "debata"
    prompt = (
        f"Based on the topic, generate a short filename (max 7 words, "
        f"no diacritics, only letters/numbers/underscores). Topic: '{topic}'"
    )
    system_prompt = "Reply only with the filename, nothing else."
    for provider in priority:
        try:
            raw_name, _ = call_ai_func(system_prompt, prompt, provider, **kwargs)
            clean = re.sub(r"[^a-z0-9_]+", "_", raw_name.strip().lower())
            clean = re.sub(r"_+", "_", clean).strip("_")
            if clean:
                return "_".join(clean.split("_")[:7])
        except Exception:
            continue
    return "debata"


def _is_rate_limit_error(err):
    msg = str(err).lower()
    code = getattr(err, "code", None) or getattr(err, "status_code", None)
    return (
        code in (429, 503)
        or "429" in msg
        or "rate limit" in msg
        or "too many requests" in msg
    )


def call_ai(
    system_prompt,
    user_prompt,
    provider,
    gemini_client=None,
    mistral_client=None,
    nim_client=None,
    gemini_models=None,
    mistral_models=None,
    nvidia_models=None,
):
    full_prompt = f"{system_prompt}\n\n---\n\n{user_prompt}"
    last_err = None

    if provider == "Gemini" and gemini_client:
        models_to_try = gemini_models or get_available_gemini_models(gemini_client)
        for model_name in models_to_try:
            for attempt in range(2):
                try:
                    response = gemini_client.models.generate_content(
                        model=model_name,
                        contents=full_prompt,
                        config=types.GenerateContentConfig(),
                    )
                    if response.text and response.text.strip():
                        return response.text, model_name
                except Exception as e:
                    last_err = e
                    if attempt == 0:
                        time.sleep(10 if _is_rate_limit_error(e) else 2)
                    else:
                        break
        raise Exception(f"All Gemini models failed. Last error: {last_err}")

    elif provider == "Mistral" and mistral_client:
        models_to_try = mistral_models or get_available_mistral_models(mistral_client)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        for model_name in models_to_try:
            for attempt in range(2):
                try:
                    response = mistral_client.chat.completions.create(
                        model=model_name, messages=messages, temperature=0.7
                    )
                    if response.choices[0].message.content:
                        return response.choices[0].message.content, model_name
                except Exception as e:
                    last_err = e
                    if attempt == 0:
                        time.sleep(15 if _is_rate_limit_error(e) else 2)
                    else:
                        break
        raise Exception(f"All Mistral models failed. Last error: {last_err}")

    elif provider == "NVIDIA NIM" and nim_client:
        models_to_try = nvidia_models or get_available_nvidia_models(nim_client)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        for model_name in models_to_try:
            temp = 0.7
            for attempt in range(2):
                try:
                    extra = (
                        {"chat_template_kwargs": {"enable_thinking": True}}
                        if "nemotron" in model_name.lower()
                        else None
                    )
                    kwargs = {
                        "model": model_name,
                        "messages": messages,
                        "temperature": temp,
                    }
                    if extra:
                        kwargs["extra_body"] = extra

                    response = nim_client.chat.completions.create(**kwargs)
                    if response.choices[0].message.content:
                        return response.choices[0].message.content, model_name
                except Exception as e:
                    last_err = e
                    error_msg = str(e).lower()
                    if "temperature" in error_msg and attempt == 0:
                        temp = 0.1
                        time.sleep(1)
                        continue
                    if extra and attempt == 0:
                        try:
                            kwargs.pop("extra_body", None)
                            response = nim_client.chat.completions.create(**kwargs)
                            if response.choices[0].message.content:
                                return response.choices[0].message.content, model_name
                        except Exception as e2:
                            last_err = e2
                        time.sleep(1)
                    elif attempt == 0:
                        time.sleep(10 if _is_rate_limit_error(e) else 2)
                    else:
                        break
        raise Exception(f"All NVIDIA models failed. Last error: {last_err}")

    raise Exception(f"Provider {provider} není dostupný nebo chybí klient.")


def call_critique_api(system_prompt, user_prompt, provider, keys):
    last_err = None

    if provider == "Gemini":
        client = genai.Client(
            api_key=keys["gemini"],
            http_options=types.HttpOptions(timeout=180000),
        )
        for model in get_available_gemini_models(client):
            for attempt in range(2):
                try:
                    r = client.models.generate_content(
                        model=model,
                        contents=f"{system_prompt}\n\n---\n\n{user_prompt}",
                        config=types.GenerateContentConfig(),
                    )
                    if r.text and r.text.strip():
                        return r.text, model
                except Exception as e:
                    last_err = e
                    if attempt == 0:
                        time.sleep(10 if _is_rate_limit_error(e) else 2)
                    else:
                        break
        raise Exception(
            f"Kritika přes Gemini selhala. Poslední chyba: {last_err}"
        )

    elif provider == "Mistral":
        client = OpenAI(
            api_key=keys["mistral"],
            base_url="https://api.mistral.ai/v1",
            timeout=180.0,
        )
        for model in get_available_mistral_models(client):
            for attempt in range(2):
                try:
                    r = client.chat.completions.create(
                        model=model,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        temperature=0.7,
                    )
                    if r.choices[0].message.content:
                        return r.choices[0].message.content, model
                except Exception as e:
                    last_err = e
                    if attempt == 0:
                        time.sleep(15 if _is_rate_limit_error(e) else 2)
                    else:
                        break
        raise Exception(
            f"Kritika přes Mistral selhala. Poslední chyba: {last_err}"
        )

    elif provider == "NVIDIA NIM":
        client = OpenAI(
            api_key=keys["nim"],
            base_url="https://integrate.api.nvidia.com/v1",
            timeout=180.0,
        )
        for model in get_available_nvidia_models(client):
            temp = 0.7
            for attempt in range(2):
                try:
                    extra = (
                        {"chat_template_kwargs": {"enable_thinking": True}}
                        if "nemotron" in model.lower()
                        else None
                    )
                    kwargs = {
                        "model": model,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "temperature": temp,
                    }
                    if extra:
                        kwargs["extra_body"] = extra
                    r = client.chat.completions.create(**kwargs)
                    if r.choices[0].message.content:
                        return r.choices[0].message.content, model
                except Exception as e:
                    last_err = e
                    error_msg = str(e).lower()
                    if "temperature" in error_msg and attempt == 0:
                        temp = 0.1
                        time.sleep(1)
                        continue
                    if extra and attempt == 0:
                        try:
                            kwargs.pop("extra_body", None)
                            r = client.chat.completions.create(**kwargs)
                            if r.choices[0].message.content:
                                return r.choices[0].message.content, model
                        except Exception as e2:
                            last_err = e2
                        time.sleep(1)
                    elif attempt == 0:
                        time.sleep(10 if _is_rate_limit_error(e) else 2)
                    else:
                        break
        raise Exception(
            f"Kritika přes NVIDIA selhala. Poslední chyba: {last_err}"
        )

    raise Exception("Neznámý poskytovatel.")
