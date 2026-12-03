"""Shop selection and management controls for the console."""
import logging

import streamlit as st

log = logging.getLogger(__name__)


def select_store(registry):
    stores = registry.list()
    if not stores:
        return None
    names = dict(stores)
    domains = list(names)
    pending = st.session_state.pop("next_selected_store", None)
    if pending in domains:
        st.session_state["selected_store"] = pending
    if st.session_state.get("selected_store") not in domains:
        st.session_state["selected_store"] = domains[0]
    previous = st.session_state.get("active_store")
    domain = st.sidebar.selectbox("切换店铺", domains, key="selected_store",
                                  format_func=lambda item: f"{names[item]} · {item}" if names[item] != item else item)
    if previous != domain:
        for key in ("product_search", "product_page", "product_sync_notice", "review_notice", "previous_navigation"):
            st.session_state.pop(key, None)
        st.session_state["active_store"] = domain
        log.info("store_selected domain=%s", domain)
    return registry.get(domain)


def show_store_management(registry, current):
    st.caption("管理店铺名称和连接信息。")
    add_tab, edit_tab = st.tabs(["添加店铺", "编辑当前店铺"])
    with add_tab:
        with st.form("add_store", clear_on_submit=True):
            name = st.text_input("店铺名称")
            domain = st.text_input("Shopify 店铺域名", placeholder="your-store.myshopify.com")
            shopify = st.text_input("Shopify API Token", type="password")
            judgeme = st.text_input("Judge.me Token", type="password")
            submitted = st.form_submit_button("添加店铺", type="primary")
        if submitted:
            try:
                registry.add(domain, name, shopify, judgeme)
            except (ValueError, OSError) as exc:
                st.error(str(exc))
            else:
                st.session_state["next_selected_store"] = domain.strip().lower()
                st.session_state["store_notice"] = "店铺已添加。"
                st.rerun()
    with edit_tab:
        if current is None:
            st.info("请先添加店铺。")
            return
        st.caption(current.domain)
        with st.form(f"edit_store_{current.domain}", clear_on_submit=True):
            name = st.text_input("店铺名称", value=current.name)
            shopify = st.text_input("更新 Shopify API Token", type="password", help="留空则保留当前凭据。")
            judgeme = st.text_input("更新 Judge.me Token", type="password", help="留空则保留当前凭据。")
            saved = st.form_submit_button("保存修改", type="primary")
        if saved:
            try:
                registry.update(current.domain, name, shopify, judgeme)
            except (ValueError, OSError) as exc:
                st.error(str(exc))
            else:
                st.session_state["store_notice"] = "店铺信息已更新。"
                st.rerun()
