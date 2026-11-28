"""连通查询页蓝图：批量 Pod、等值标签筛选、分页展示阻断链路。"""
from __future__ import annotations

from flask import Blueprint, render_template, request

from .connectivity import PAGE_SIZE, query_connectivity
from .parser import (
    MAX_POLICIES,
    FormError,
    parse_bulk_pods,
    parse_label_filter,
    parse_policies,
)
from .seed import seed_connectivity_view

connectivity_bp = Blueprint("connectivity", __name__)

PAGE_SIZES = (10, 25, 50, 100)


def _parse_page(raw: str) -> int:
    try:
        page = int(raw)
    except (TypeError, ValueError):
        return 1
    return max(1, page)


def _parse_page_size(raw: str) -> int:
    try:
        page_size = int(raw)
    except (TypeError, ValueError):
        return PAGE_SIZE
    return page_size if page_size in PAGE_SIZES else PAGE_SIZE


def _policy_indices(form) -> list:
    return sorted(
        {int(key.rsplit("_", 1)[1]) for key in form if key.startswith("policy_name_")}
    )


def _policies_view(form) -> list:
    """保留策略表原始输入，供校验失败或翻页后原样回填。"""
    policies = []
    for i in _policy_indices(form):
        policies.append(
            {
                "name": form.get(f"policy_name_{i}") or "",
                "selector_text": form.get(f"policy_selector_{i}") or "",
                "ingress": bool(form.get(f"policy_ingress_{i}")),
                "egress": bool(form.get(f"policy_egress_{i}")),
                "ingress_peers_text": form.get(f"policy_ingress_peers_{i}") or "",
                "egress_peers_text": form.get(f"policy_egress_peers_{i}") or "",
            }
        )
    return policies


def _view_from_form(form, policies_view) -> dict:
    return {
        "pods_text": form.get("pods_text") or "",
        "policies": policies_view,
        "source_filter": form.get("source_filter") or "",
        "destination_filter": form.get("destination_filter") or "",
        "page_size": _parse_page_size(form.get("page_size") or ""),
    }


def _render(view, result, error, status=200):
    return (
        render_template(
            "connectivity.html",
            view=view,
            result=result,
            error=error,
            max_policies=MAX_POLICIES,
            page_sizes=PAGE_SIZES,
        ),
        status,
    )


def _run_query(form):
    """解析一次请求的输入并查询；返回 (view, result, error)。"""
    policies_view = _policies_view(form)
    view = _view_from_form(form, policies_view)
    try:
        pods = parse_bulk_pods(view["pods_text"])
        policies = parse_policies(form)
        source_filter = parse_label_filter(view["source_filter"], "发端筛选标签")
        destination_filter = parse_label_filter(
            view["destination_filter"], "收端筛选标签"
        )
    except FormError as exc:
        return view, None, str(exc)

    result = query_connectivity(
        pods,
        policies,
        source_filter=source_filter,
        destination_filter=destination_filter,
        page=_parse_page(form.get("page") or "1"),
        page_size=view["page_size"],
    )
    return view, result, None


@connectivity_bp.get("/")
def index():
    return _render(seed_connectivity_view(), None, None)


@connectivity_bp.post("/query")
def query():
    view, result, error = _run_query(request.form)
    if error:
        return _render(view, None, error, status=400)
    return _render(view, result, None)
