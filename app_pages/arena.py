import re
import streamlit as st
import time
import os
import base64
from datetime import datetime
from google import genai
from google.genai import types
from openai import OpenAI

from utils.config import t
from utils.config import get_secret
from utils.state import init_state
from utils.ai_providers import (
    get_available_gemini_models, get_available_mistral_models, get_available_nvidia_models,
    get_delay_for_provider, enhance_role_prompt, build_judge_prompt,
    generate_filename_from_topic, call_ai, call_critique_api,
)
from utils.pdf_export import generate_pdf, extract_text_from_file
from utils.storage import (
    get_next_counter, get_r2_client, save_critique_result,
    reset_critique_state, log_debate_event, rebuild_totals_from_files,
)

init_state()

if "debate_type" not in st.session_state: st.session_state.debate_type = "advanced"

if "summary_md" not in st.session_state: st.session_state.summary_md = ""
if "summary_pdf" not in st.session_state: st.session_state.summary_pdf = b""
if "summary_base_name" not in st.session_state: st.session_state.summary_base_name = ""


def get_display_name(name, temp_key, exp_key):
    if not name: return ""
    parts = []
    if temp_key and temp_key != "undefined": parts.append(t(f"temperament_{temp_key}"))
    if exp_key and exp_key != "undefined": parts.append(t(f"expertise_{exp_key}"))
    if not parts: return name
    return f"{name} ({', '.join(parts)})"


def get_document_names():
    """Názvy nahraných podkladů (z hlaviček '--- Document: x ---' ve spojeném textu)."""
    text = st.session_state.get("topic_document_text", "")
    return re.findall(r"^--- Document: (.+?) ---$", text, flags=re.MULTILINE)


def get_document_block():
    """Blok s podklady pro prompt. Prázdný řetězec, pokud žádné podklady nejsou."""
    text = st.session_state.get("topic_document_text", "").strip()
    if not text: return ""
    if st.session_state.lang == "cs":
        return f"PODKLADOVÉ DOKUMENTY (vycházej z nich a odkazuj se na ně):\n{text}\n\n"
    return f"SOURCE DOCUMENTS (base your arguments on them and refer to them):\n{text}\n\n"


def history_for_ai(history):
    """Historie pro prompty: chybové hlášky API nepatří mezi argumenty debatérů."""
    return "\n".join([f"{s}: {txt}" for s, txt, m in history if m not in ("Error", "API Error")])


def get_personas_md(name_a, name_b, name_c, mode, is_simple):
    lang = st.session_state.lang
    header = "## Definice diskutujících\n\n" if lang == "cs" else "## Debater Definitions\n\n"
    human_label = "- Člověk" if lang == "cs" else "- Human"

    md = header
    if st.session_state.get("role_a_prompt"):
        md += f"**{name_a}**\n- {st.session_state.role_a_prompt}\n\n"

    if mode in ["ai_vs_ai", "ai_vs_ai_vs_ai", "ai_vs_ai_vs_human"]:
        if st.session_state.get("role_b_prompt"):
            md += f"**{name_b}**\n- {st.session_state.role_b_prompt}\n\n"
    elif mode in ["ai_vs_human", "ai_vs_human_vs_human"]:
        md += f"**{st.session_state.role_b_name}**\n{human_label}\n\n"

    if not is_simple and mode == "ai_vs_ai_vs_ai":
        if st.session_state.get("role_c_prompt"):
            md += f"**{name_c}**\n- {st.session_state.role_c_prompt}\n\n"
    elif not is_simple and mode == "ai_vs_ai_vs_human":
        md += f"**{st.session_state.role_c_name}**\n{human_label}\n\n"

    md += "---\n\n"
    return md


def render_downloads():
    base_name = st.session_state.get("file_base_name", "debata")
    col1, col2 = st.columns(2)

    with col1:
        st.download_button(
            label=t('dl_md'),
            data=st.session_state.md_content,
            file_name=f"{base_name}.md",
            mime="text/markdown",
            use_container_width=True,
        )
    with col2:
        if st.session_state.pdf_bytes:
            st.download_button(
                label=t('dl_pdf'),
                data=st.session_state.pdf_bytes,
                file_name=f"{base_name}.pdf",
                mime="application/pdf",
                use_container_width=True,
            )


def render_critique_ui(available_providers_list):
    if not st.session_state.md_content: return
    st.divider(); st.subheader(t("critique_title")); st.caption(t("critique_caption"))

    def start_critique(): st.session_state.show_critique_ui = True

    if not st.session_state.get("show_critique_ui") and not st.session_state.critique_md:
        st.button(t("start_critique"), type="primary", use_container_width=True, on_click=start_critique)
    if not (st.session_state.get("show_critique_ui") or st.session_state.critique_md): return

    tab_api, tab_ext = st.tabs([t("tab_api"), t("tab_ext")])

    with tab_api:
        if not available_providers_list:
            st.warning(t("err_no_provider_critique"))
        else:
            options = [f"{p} (API)" for p in available_providers_list]
            selected = st.selectbox(t("provider_select"), options, key="critique_api_provider")
            provider = selected.replace(" (API)", "")
            if st.button(f"{t('critique_gen')} {provider}", type="primary"):
                keys = {
                    "gemini": st.session_state.gemini_key.strip(),
                    "nim": st.session_state.nim_key.strip(),
                    "mistral": st.session_state.mistral_key.strip(),
                }
                with st.spinner(f"{provider}..."):
                    try:
                        critique_text, model_used = call_critique_api(
                            "You are an independent reviewer.",
                            f"Evaluate this debate: {st.session_state.md_content}",
                            provider, keys,
                        )
                        ok, err, base_name = save_critique_result(critique_text, model_used)
                        if not ok: st.warning(t("err_local_r2", err=err))
                    except Exception as e:
                        st.error(f"{t('err_api')} {e}")

    with tab_ext:
        st.info(t("ext_info"))

        if st.session_state.pdf_bytes:
            st.download_button(
                label=t("ext_step1"),
                data=st.session_state.pdf_bytes,
                file_name=f"{st.session_state.file_base_name}.pdf",
                mime="application/pdf",
                use_container_width=True,
            )

        st.markdown(f"**{t('ext_step2')}**")
        chats = {
            "ChatGPT": "https://chatgpt.com", "Claude": "https://claude.ai",
            "Gemini": "https://google.com", "Perplexity": "https://perplexity.ai",
            "DeepSeek": "https://deepseek.com", "Copilot": "https://microsoft.com",
            "Le Chat (Mistral)": "https://mistral.ai",
        }
        cols = st.columns(4)
        for i, (name, url) in enumerate(chats.items()):
            cols[i % 4].markdown(
                f'<a href="{url}" target="_blank" style="display:block; text-align:center; padding:8px; background:#e2e8f0; color:#2d3748; text-decoration:none; border-radius:5px; margin-bottom:5px; font-size:14px;">{name}</a>',
                unsafe_allow_html=True,
            )

        st.markdown(f"**{t('ext_step3')}**")
        if st.session_state.lang == "cs":
            prompt_for_ext = (
                f"Přečti přiložené PDF s diskuzí na téma: '{st.session_state.current_topic}'. "
                "Proveď nezávislou kritiku: zhodnoť relevanci, kvalitu argumentace obou stran "
                "a recenzuj verdikt rozhodčího. Navrhni vyváženější verdikt, pokud s ním nesouhlasíš."
            )
        else:
            prompt_for_ext = (
                f"Read the attached PDF with the debate on the topic: '{st.session_state.current_topic}'. "
                "Provide an independent critique: evaluate the relevance, the quality of arguments on both sides, "
                "and review the judge's verdict. Propose a more balanced verdict if you disagree with it."
            )
        st.code(prompt_for_ext, language=None)

        st.markdown(f"**{t('ext_step4')}**")
        pasted = st.text_area(
            "Result:", height=150, key="critique_pasted_ext",
            label_visibility="collapsed", placeholder="Paste the critique result here...",
        )
        if st.button(t("save_critique"), key="btn_save_ext"):
            if pasted.strip():
                ok, err, base_name = save_critique_result(pasted, "External AI (manual)")
                if not ok: st.warning(t("err_local_r2", err=err))
            else:
                st.error(t("err_critique_empty"))

    if st.session_state.critique_md:
        st.divider(); st.subheader(t("ready_critique"))
        col1, col2 = st.columns(2)
        with col1:
            st.download_button(
                label=t("dl_critique_md"),
                data=st.session_state.critique_md,
                file_name=f"{st.session_state.critique_base}.md",
                mime="text/markdown",
                use_container_width=True,
            )
        with col2:
            if st.session_state.critique_pdf:
                st.download_button(
                    label=t("dl_critique_pdf"),
                    data=st.session_state.critique_pdf,
                    file_name=f"{st.session_state.critique_base}.pdf",
                    mime="application/pdf",
                    use_container_width=True,
                )
        with st.expander(t("preview_critique"), expanded=False):
            st.markdown(st.session_state.critique_md)


def save_summary_to_state_and_r2(summary_text, model_name="External AI"):
    st.session_state.summary_md = (
        f"# {t('summary_title')}: {st.session_state.current_topic}\n\n"
        f"**Datum:** {datetime.now().strftime('%d.%m.%Y %H:%M')}\n\n"
        f"{summary_text}\n\n<small>Model: {model_name}</small>"
    )
    st.session_state.summary_pdf = generate_pdf(st.session_state.summary_md)
    base_name = st.session_state.get("file_base_name", "debata")
    base = f"{base_name}_souhrn"
    st.session_state.summary_base_name = base
    try:
        s3 = get_r2_client()
        bucket = get_secret("R2_BUCKET_NAME")
        s3.put_object(Bucket=bucket, Key=f"summary/markdown/{base}.md", Body=st.session_state.summary_md.encode("utf-8"))
        s3.put_object(Bucket=bucket, Key=f"summary/pdf/{base}.pdf", Body=st.session_state.summary_pdf)
        return True, base
    except Exception as e:
        return False, str(e)


def render_summary_ui(available_providers_list):
    if not st.session_state.md_content: return
    st.divider(); st.subheader(t("summary_title")); st.caption(t("summary_caption"))
    has_critique = bool(st.session_state.get("critique_md"))
    tab_api, tab_ext = st.tabs([t("tab_api"), t("tab_ext")])

    with tab_api:
        if not available_providers_list:
            st.warning(t("no_key_summary"))
        else:
            selected = st.selectbox(t("summary_provider"), available_providers_list, key="summary_api_provider")
            if has_critique:
                st.info(t("summary_has_critique"))
            else:
                st.info(t("summary_no_critique"))

            if st.button(f"{t('gen_summary_btn')} {selected}", type="primary"):
                with st.spinner(t("summary_generating")):
                    sys_prompt = t("judge_prompt")
                    context_text = f"{t('topic')}:\n" + st.session_state.md_content
                    if has_critique:
                        context_text += f"\n\nNEZÁVISLÁ KRITIKA / CRITIQUE:\n" + st.session_state.critique_md
                        sys_prompt += (
                            " Zohledni také nezávislou kritiku a zapracuj její postřehy do závěru."
                            if st.session_state.lang == "cs"
                            else " Also take into account the independent critique and incorporate its insights into the conclusion."
                        )
                    try:
                        ai_kwargs = {
                            "gemini_client": st.session_state.get("gemini_client"),
                            "mistral_client": st.session_state.get("mistral_client"),
                            "nim_client": st.session_state.get("nim_client"),
                            "gemini_models": st.session_state.get("gemini_models"),
                            "mistral_models": st.session_state.get("mistral_models"),
                            "nvidia_models": st.session_state.get("nvidia_models"),
                        }
                        summary_text, model_used = call_ai(sys_prompt, context_text, selected, **ai_kwargs)
                        ok, res = save_summary_to_state_and_r2(summary_text, model_used)
                        if ok:
                            st.success(t("summary_saved"))
                        else:
                            st.warning(f"{t('summary_save_err')} {res}")
                    except Exception as e:
                        st.error(f"{t('summary_err')} {e}")

    with tab_ext:
        st.info(t("summary_ext_info"))

        if st.session_state.pdf_bytes:
            st.download_button(
                label=t("summary_ext_step1"),
                data=st.session_state.pdf_bytes,
                file_name=f"{st.session_state.file_base_name}.pdf",
                mime="application/pdf",
                use_container_width=True,
            )

        st.markdown(f"**{t('summary_ext_step2')}**")
        chats = {
            "ChatGPT": "https://chatgpt.com", "Claude": "https://claude.ai",
            "Gemini": "https://google.com", "Perplexity": "https://perplexity.ai",
            "DeepSeek": "https://deepseek.com", "Copilot": "https://microsoft.com",
            "Le Chat (Mistral)": "https://mistral.ai",
        }
        cols = st.columns(4)
        for i, (name, url) in enumerate(chats.items()):
            cols[i % 4].markdown(
                f'<a href="{url}" target="_blank" style="display:block; text-align:center; padding:8px; background:#e2e8f0; color:#2d3748; text-decoration:none; border-radius:5px; margin-bottom:5px; font-size:14px;">{name}</a>',
                unsafe_allow_html=True,
            )
        st.markdown(f"**{t('summary_ext_step3')}**")
        if st.session_state.lang == "cs":
            prompt_for_ext = (
                f"Přečti přiložené PDF s diskuzí na téma: '{st.session_state.current_topic}'. "
                "Vytvoř strukturovaný souhrn s těmito sekcemi: Hlavní shody, Hlavní neshody, Závěr. Buď stručný a výstižný."
            )
            if has_critique:
                prompt_for_ext += " Zohledni také nezávislou kritiku, která je součástí PDF, a zapracuj její postřehy do závěru."
        else:
            prompt_for_ext = (
                f"Read the attached PDF with the debate on the topic: '{st.session_state.current_topic}'. "
                "Create a structured summary with these sections: Main Agreements, Main Disagreements, Conclusion. Be concise but accurate."
            )
            if has_critique:
                prompt_for_ext += " Also take into account the independent critique that is part of the PDF and incorporate its insights into the conclusion."
        st.code(prompt_for_ext, language=None)
        st.markdown(f"**{t('summary_ext_step4')}**")
        pasted_summary = st.text_area(
            t("summary_ext_paste"), height=150, key="summary_pasted_ext",
            label_visibility="collapsed", placeholder=t("summary_ext_placeholder"),
        )
        if st.button(t("summary_ext_save"), key="btn_save_ext_summary", type="primary"):
            if pasted_summary.strip():
                ok, res = save_summary_to_state_and_r2(pasted_summary, "External AI (manual)")
                if ok:
                    st.success(t("summary_ext_saved")); st.rerun()
                else:
                    st.warning(f"{t('summary_ext_err')} {res}")
            else:
                st.error(t("err_summary_empty"))

    if st.session_state.get("summary_md"):
        st.markdown("---"); st.subheader(t("summary_ready"))
        with st.expander(t("summary_preview"), expanded=True):
            st.markdown(st.session_state.summary_md)

        base = st.session_state.summary_base_name
        col1, col2 = st.columns(2)
        with col1:
            st.download_button(
                label=t("summary_dl_md"),
                data=st.session_state.summary_md,
                file_name=f"{base}.md",
                mime="text/markdown",
                use_container_width=True,
            )
        with col2:
            if st.session_state.summary_pdf:
                st.download_button(
                    label=t("summary_dl_pdf"),
                    data=st.session_state.summary_pdf,
                    file_name=f"{base}.pdf",
                    mime="application/pdf",
                    use_container_width=True,
                )


# --- ÚVODNÍ STRÁNKA ---
if not st.session_state.debate_active:

    current_dir = os.path.dirname(os.path.abspath(__file__))
    root_dir = os.path.dirname(current_dir)
    logo_path = os.path.join(root_dir, "ai_arena.png")

    logo_b64 = ""
    if os.path.exists(logo_path):
        with open(logo_path, "rb") as f:
            logo_b64 = base64.b64encode(f.read()).decode("utf-8")
    else:
        st.error(f"⚠️ Soubor s logem nebyl nalezen! Očekávaná cesta: {logo_path}")

    clean_title = t("debate_title").replace("🗣️", "").strip()

    if logo_b64:
        st.markdown(
            f'<div style="display: flex; justify-content: center; align-items: center; gap: 20px; margin-top: 20px; margin-bottom: 40px;">'
            f'<img src="data:image/png;base64,{logo_b64}" style="height: 110px; filter: drop-shadow(0 0 15px rgba(255, 51, 51, 0.5));">'
            f'<h1 style="color: #ff3333; font-weight: 900; letter-spacing: 2px; margin: 0;">{clean_title}</h1>'
            f'</div>',
            unsafe_allow_html=True,
        )
    else:
        st.markdown(
            f'<h1 style="text-align: center; color: #ff3333; font-weight: 900; letter-spacing: 2px; margin-top: 20px; margin-bottom: 40px;">{clean_title}</h1>',
            unsafe_allow_html=True,
        )

    st.info(t("tip"), icon="💡")
    st.caption(t("debate_caption"))
    st.divider()

    def reset_and_start(debate_type):
        st.session_state.debate_type = debate_type
        st.session_state.setup_step = 1
        for k in list(st.session_state.keys()):
            if k.startswith("w_"):
                del st.session_state[k]
        st.switch_page("app_pages/setup.py")

    col1, col2 = st.columns(2)
    with col1:
        if st.button(t("simple_debate"), type="primary", use_container_width=True):
            reset_and_start("simple")
    with col2:
        if st.button(t("advanced_debate"), use_container_width=True):
            reset_and_start("advanced")

    st.stop()


# --- POKUD DEBATA BĚŽÍ, POKRAČUJE ZDE ---
is_simple = st.session_state.get("debate_type", "advanced") == "simple"
available_providers = []
if st.session_state.gemini_key.strip(): available_providers.append("Gemini")
if st.session_state.mistral_key.strip(): available_providers.append("Mistral")
if st.session_state.nim_key.strip(): available_providers.append("NVIDIA NIM")

models_mtime = os.path.getmtime("models.json") if os.path.exists("models.json") else 0

ai_sig = (
    st.session_state.gemini_key.strip(),
    st.session_state.mistral_key.strip(),
    st.session_state.nim_key.strip(),
    st.session_state.get("custom_gemini_model", ""),
    st.session_state.get("custom_mistral_model", ""),
    st.session_state.get("custom_nvidia_model", ""),
    models_mtime,
)
if st.session_state.get("ai_sig") != ai_sig:
    _gemini_client = (
        genai.Client(api_key=st.session_state.gemini_key.strip(), http_options=types.HttpOptions(timeout=180000))
        if "Gemini" in available_providers else None
    )
    _mistral_client = (
        OpenAI(api_key=st.session_state.mistral_key.strip(),
               base_url="https://api.mistral.ai/v1",   # ✅ OPRAVENO
               timeout=180.0)
        if "Mistral" in available_providers else None
    )
    _nim_client = (
        OpenAI(api_key=st.session_state.nim_key.strip(),
               base_url="https://integrate.api.nvidia.com/v1",   # ✅ OPRAVENO
               timeout=180.0)
        if "NVIDIA NIM" in available_providers else None
    )

    st.session_state.gemini_client = _gemini_client
    st.session_state.mistral_client = _mistral_client
    st.session_state.nim_client = _nim_client
    st.session_state.gemini_models = get_available_gemini_models(_gemini_client) if _gemini_client else []
    st.session_state.mistral_models = get_available_mistral_models(_mistral_client) if _mistral_client else []
    st.session_state.nvidia_models = get_available_nvidia_models(_nim_client) if _nim_client else []
    st.session_state.ai_sig = ai_sig

gemini_client = st.session_state.gemini_client
mistral_client = st.session_state.mistral_client
nim_client = st.session_state.nim_client
gemini_models = st.session_state.gemini_models
mistral_models = st.session_state.mistral_models
nvidia_models = st.session_state.nvidia_models
ai_kwargs = {
    "gemini_client": gemini_client, "mistral_client": mistral_client, "nim_client": nim_client,
    "gemini_models": gemini_models, "mistral_models": mistral_models, "nvidia_models": nvidia_models,
}

mode = "ai_vs_ai" if is_simple else st.session_state.debate_mode
participants = []
lang = st.session_state.lang

if is_simple:
    name_a_display = st.session_state.role_a_name
    name_b_display = st.session_state.role_b_name
    name_c_display = ""
else:
    name_a_display = get_display_name(st.session_state.role_a_name, st.session_state.temperament_a, st.session_state.expertise_a)
    name_b_display = get_display_name(st.session_state.role_b_name, st.session_state.temperament_b, st.session_state.expertise_b)
    name_c_display = get_display_name(st.session_state.role_c_name, st.session_state.temperament_c, st.session_state.expertise_c)

prompt_a = enhance_role_prompt(st.session_state.role_a_prompt, st.session_state.temperament_a, st.session_state.expertise_a, st.session_state.response_length, st.session_state.debate_rules, lang)
participants.append({"name": name_a_display, "type": "ai", "provider": st.session_state.provider_a, "prompt": prompt_a, "avatar": "🔵"})

if mode in ["ai_vs_human", "ai_vs_human_vs_human"]:
    participants.append({"name": st.session_state.role_b_name, "type": "human", "avatar": "🧑‍💻"})
else:
    prompt_b = enhance_role_prompt(st.session_state.role_b_prompt, st.session_state.temperament_b, st.session_state.expertise_b, st.session_state.response_length, st.session_state.debate_rules, lang)
    participants.append({"name": name_b_display, "type": "ai", "provider": st.session_state.provider_b, "prompt": prompt_b, "avatar": "🔴"})

if mode in ["ai_vs_ai_vs_ai", "ai_vs_ai_vs_human", "ai_vs_human_vs_human"] and not is_simple:
    if mode in ["ai_vs_ai_vs_human", "ai_vs_human_vs_human"]:
        participants.append({"name": st.session_state.role_c_name, "type": "human", "avatar": "🧑‍💻"})
    else:
        prompt_c = enhance_role_prompt(st.session_state.role_c_prompt, st.session_state.temperament_c, st.session_state.expertise_c, st.session_state.response_length, st.session_state.debate_rules, lang)
        participants.append({"name": name_c_display, "type": "ai", "provider": st.session_state.provider_c, "prompt": prompt_c, "avatar": "🟢"})

st.markdown(f"### 📌 {t('topic')}: {st.session_state.current_topic}")
if st.session_state.get("topic_summary"):
    st.info(st.session_state.topic_summary)

personas_md = get_personas_md(name_a_display, name_b_display, name_c_display, mode, is_simple)
expander_title = "👤 Definice diskutujících (s čím do diskuze šli)" if lang == "cs" else "👤 Debater Definitions (their starting points)"
with st.expander(expander_title, expanded=False):
    st.markdown(personas_md.replace("## Definice diskutujících\n\n", "").replace("## Debater Definitions\n\n", ""))

if "debate_start_time" not in st.session_state:
    st.session_state.debate_start_time = time.time()

for i, (sender, text, model) in enumerate(st.session_state.full_history):
    is_human = model == "Human"
    avatar = next((p["avatar"] for p in participants if p["name"] == sender), "🔵")
    with st.chat_message("user" if is_human else "assistant", avatar=avatar):
        st.markdown(f"{sender}:\n\n{text}")
        if not is_human:
            st.caption(f"🤖 {model}")

if not st.session_state.debate_finished:
    human_turn_ready = False

    while st.session_state.current_round < st.session_state.max_rounds:
        current_speaker = participants[st.session_state.turn_index]
        if current_speaker["type"] == "human":
            human_turn_ready = True
            break

        with st.spinner(f"{current_speaker['name']} {t('thinking')}"):
            time.sleep(get_delay_for_provider(current_speaker["provider"]))
            context = f"{t('topic')}: '{st.session_state.current_topic}'.\n\n{get_document_block()}Context:\n"
            context += history_for_ai(st.session_state.full_history[-st.session_state.memory_limit:])
            context += (
                f"\nNyní jsi na řadě ty ({current_speaker['name']}). Reaguj na argumenty ostatních."
                if st.session_state.lang == "cs"
                else f"\nIt is your turn now ({current_speaker['name']}). Respond to the arguments of others."
            )
            try:
                resp, mod = call_ai(current_speaker["prompt"], context, current_speaker["provider"], **ai_kwargs)
            except Exception as e:
                resp, mod = f"{t('err_api')} {e}", "Error"

        st.session_state.full_history.append((current_speaker["name"], resp, mod))
        with st.chat_message("assistant", avatar=current_speaker["avatar"]):
            st.markdown(f"**{current_speaker['name']}:**\n\n{resp}")   # ✅ OPRAVENO
            st.caption(f"🤖 {mod}")

        st.session_state.turn_index += 1
        if st.session_state.turn_index >= len(participants):
            st.session_state.turn_index = 0
            st.session_state.current_round += 1

        if st.session_state.current_round >= st.session_state.max_rounds:
            duration = 0
            if "debate_start_time" in st.session_state:
                duration = int(time.time() - st.session_state.debate_start_time)
            if st.session_state.get("logged_debate_id") != st.session_state.get("debate_start_time"):
                providers_used = [p["provider"] for p in participants if p["type"] == "ai"] + [st.session_state.provider_mod]
                log_debate_event("debate_completed", {
                    "topic": st.session_state.current_topic,
                    "mode": mode,
                    "is_simple": is_simple,
                    "duration_sec": duration,
                    "rounds": st.session_state.max_rounds,
                    "lang": st.session_state.lang,
                    "providers": providers_used,
                })
                st.session_state.logged_debate_id = st.session_state.get("debate_start_time")

            time.sleep(get_delay_for_provider(st.session_state.provider_mod))
            personas_header = "DEFINICE DISKUTUJÍCÍCH:\n" if lang == "cs" else "DEBATER DEFINITIONS:\n"
            personas_block_context = personas_header
            if st.session_state.role_a_prompt:
                personas_block_context += f"{name_a_display}: {st.session_state.role_a_prompt}\n"
            if mode in ["ai_vs_ai", "ai_vs_ai_vs_ai", "ai_vs_ai_vs_human"] and st.session_state.role_b_prompt:
                personas_block_context += f"{name_b_display}: {st.session_state.role_b_prompt}\n"
            if not is_simple and mode == "ai_vs_ai_vs_ai" and st.session_state.role_c_prompt:
                personas_block_context += f"{name_c_display}: {st.session_state.role_c_prompt}\n"

            judge_history = st.session_state.full_history[-max(20, st.session_state.memory_limit * 2):]
            summary_context = (
                f"{t('topic')}: '{st.session_state.current_topic}'\n\n"
                f"{get_document_block()}{personas_block_context}\nPRŮBĚH DEBATY:\n"
                + history_for_ai(judge_history)
            )
            base_judge_prompt = (
                "Jsi přísný a nestranný rozhodčí. Zhodnoť průběh debaty."
                if st.session_state.lang == "cs"
                else "You are a strict and impartial judge. Evaluate the debate."
            )
            judge_prompt = build_judge_prompt(base_judge_prompt, st.session_state.debate_goal, lang)
            with st.spinner(t("thinking")):
                try:
                    final_sum, mod_mod = call_ai(judge_prompt, summary_context, st.session_state.provider_mod, **ai_kwargs)
                except Exception as e:
                    final_sum = f"{t('err_api')} {e}"; mod_mod = "API Error"
            st.session_state.final_summary = final_sum
            st.session_state.model_mod_used = mod_mod
            with st.chat_message("assistant", avatar="⚖️"):
                st.markdown(f"**{t('judge')}:**")      # ✅ OPRAVENO
                st.markdown(final_sum)
                st.caption(f"🤖 {mod_mod}")

            with st.spinner(t("thinking")):
                md_history = "".join(
                    [f"### {s}\n{txt}\n\nModel: {m}\n\n---\n\n" for s, txt, m in st.session_state.full_history]
                )
                doc_names = get_document_names()
                docs_line = (
                    f"{'Podklady' if lang == 'cs' else 'Documents'}: {', '.join(doc_names)}\n\n"
                    if doc_names else ""
                )
                st.session_state.md_content = (
                    f"# {t('topic')}: {st.session_state.current_topic}\n\n"
                    + docs_line + personas_md + md_history
                    + f"### {t('judge')}\n{final_sum}"
                )
                st.session_state.pdf_bytes = generate_pdf(st.session_state.md_content)

            try:
                counter = get_next_counter()
            except Exception:
                counter = datetime.now().strftime("%Y%m%d%H%M%S")
            st.session_state.file_counter = counter

            time.sleep(2.0)
            filename_base = generate_filename_from_topic(
                st.session_state.current_topic, call_ai, available_providers, **ai_kwargs
            )
            full_base = f"{counter}_{filename_base}"
            st.session_state.file_base_name = full_base

            try:
                s3 = get_r2_client(); bucket = get_secret("R2_BUCKET_NAME")
                if is_simple:
                    md_path = f"simply_discussion/markdown/{full_base}.md"
                    pdf_path = f"simply_discussion/pdf/{full_base}.pdf"
                else:
                    md_path = f"advanced_discussion/markdown/{full_base}.md"
                    pdf_path = f"advanced_discussion/pdf/{full_base}.pdf"
                s3.put_object(Bucket=bucket, Key=md_path, Body=st.session_state.md_content.encode("utf-8"))
                s3.put_object(Bucket=bucket, Key=pdf_path, Body=st.session_state.pdf_bytes)
                rebuild_totals_from_files.clear()
            except Exception as e:
                st.error(t("err_r2", err=e))

            st.session_state.debate_finished = True
            st.rerun()

    # ✅ OPRAVENO: lidský vstup se vykreslí i po `break` z while smyčky.
    if human_turn_ready and not st.session_state.debate_finished:
        current_speaker = participants[st.session_state.turn_index]
        prompt_text = f"{current_speaker['name']}, {t('human_turn_waiting')}"
        human_input = st.chat_input(prompt_text)
        if human_input:
            st.session_state.full_history.append((current_speaker["name"], human_input, "Human"))
            st.session_state.turn_index += 1
            if st.session_state.turn_index >= len(participants):
                st.session_state.turn_index = 0
                st.session_state.current_round += 1
            st.rerun()

else:
    with st.chat_message("assistant", avatar="⚖️"):
        st.markdown(f"**{t('judge')}:**\n\n{st.session_state.final_summary}")   # ✅ OPRAVENO (konzistence)
        st.caption(f"🤖 {st.session_state.model_mod_used}")
    st.divider()
    render_downloads()
    if not is_simple:
        render_critique_ui(available_providers)
        render_summary_ui(available_providers)

st.divider()
if st.session_state.debate_finished:
    if st.button(t("new_debate"), use_container_width=True):
        st.session_state.debate_active = False
        st.session_state.debate_finished = False
        st.session_state.full_history = []
        st.session_state.summary_md = ""
        reset_critique_state()
        st.rerun()
