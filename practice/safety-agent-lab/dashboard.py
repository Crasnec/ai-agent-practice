"""Local Streamlit UI for the synthetic safety-agent lab."""
import os
from urllib.parse import quote

import requests
import streamlit as st

session = requests.Session()
session.trust_env = False


class ApiError(Exception):
    """Bounded display message for a local API error."""


def api(method, path, **kwargs):
    port = os.getenv("SAFETY_API_PORT", "8000")
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise ApiError("API 포트 설정을 확인하세요.")
    try:
        result = session.request(method, f"http://127.0.0.1:{port}{path}",
                                 timeout=(3, 90), allow_redirects=False, **kwargs)
        if 300 <= result.status_code < 400:
            raise requests.HTTPError(response=result)
        result.raise_for_status()
        return result.json()
    except requests.HTTPError as exc:
        code = exc.response.status_code if exc.response is not None else "미확인"
        reason = f"HTTP {code}"
    except requests.Timeout:
        reason = "응답 시간 초과"
    except requests.RequestException:
        reason = "응답 또는 연결 오류"
    raise ApiError(f"{method} {path} · {reason}. 실행 상태와 입력을 확인한 뒤 다시 시도하세요.")


def show_request(method, path, **kwargs):
    try:
        return api(method, path, **kwargs)
    except ApiError as exc:
        st.error(str(exc))
        return None


def select_evaluation(runs, dataset_sha, run_id=None):
    """Sort and select runs only from the active dataset fingerprint."""
    selected_rows = sorted(
        (run for run in runs if run["dataset_sha"] == dataset_sha),
        key=lambda run: run["id"],
    )
    if not selected_rows:
        return [], None
    selected = next((run for run in selected_rows if run["id"] == run_id), selected_rows[-1])
    return selected_rows, selected


def agent_tab():
    question = st.text_area("질문")
    profile = st.selectbox("실행 프로필", ["improved", "baseline"], key="agent_profile")
    if st.button("검색 및 답변"):
        st.session_state.pop("last_agent_result", None)
        result = show_request("POST", "/agent/run", json={"question": question, "profile": profile})
        if result is not None:
            st.session_state["last_agent_result"] = result
    result = st.session_state.get("last_agent_result")
    if result is None:
        return
    failed = result.get("status") != "success"
    if failed:
        st.error("시스템 처리에 실패했습니다. 로그와 요청을 확인한 뒤 다시 시도하세요.")
    elif result.get("abstained"):
        st.warning(result.get("answer", "근거가 부족해 답변을 보류했습니다."))
    else:
        st.success(result.get("answer", ""))
    trace = result.get("trace_id")
    calls = (result.get("usage") or {}).get("llm_generation_calls", 0) if result.get("mode") == "LIVE" else 0
    st.caption(f"Trace: {trace} · {result.get('latency_ms', '미측정')}ms · 모드 {result.get('mode', 'OFFLINE')} · "
               f"외부 모델 호출 {calls}회 · 토큰 {result.get('input_tokens', 0)}/{result.get('output_tokens', 0)}")
    if result.get("error"):
        st.caption(f"오류 분류: {result['error']}")
    st.dataframe(result.get("citations", []))
    with st.expander("검색 근거 및 MCP 호출"):
        st.json(result.get("hits", []))
        st.json(result.get("steps", []))
    if trace:
        note = st.text_input("피드백")
        helpful = st.button("도움됨")
        inaccurate = st.button("부정확함")
        if helpful or inaccurate:
            saved = show_request("POST", "/feedback",
                                 json={"trace_id": trace, "helpful": helpful, "note": note})
            if saved is not None:
                st.success("피드백을 저장했습니다.")


def data_tab():
    with st.form("ingest"):
        doc = st.text_input("문서 ID")
        category = st.selectbox("카테고리", ["fall", "equipment", "management", "accidents"])
        title = st.text_input("제목")
        url = st.text_input("공식 출처")
        path = st.text_input("승인된 로컬 PDF 경로", value="data/")
        sha = st.text_input("검증된 SHA-256")
        if st.form_submit_button("후보 버전 적재"):
            staged = show_request("POST", "/documents/ingest",
                                  json={"doc": doc, "category": category, "title": title,
                                        "url": url, "path": path, "sha": sha})
            if staged is not None:
                st.json(staged)
    with st.form("activate"):
        doc = st.text_input("활성화 문서 ID")
        version = st.number_input("검토 완료 버전 ID", min_value=1, step=1)
        confirmed = st.checkbox("후보 검색, 출처 및 품질 검토 완료")
        if st.form_submit_button("활성화"):
            if confirmed:
                activation = show_request("POST", "/documents/activate",
                                          json={"doc": doc, "version": int(version)})
                if activation is not None:
                    st.json(activation)
            else:
                st.warning("후보 검토를 먼저 완료하세요.")
    inactive = st.text_input("비활성화 문서 ID")
    if st.button("비활성화"):
        if inactive.strip():
            deactivation = show_request("DELETE", "/documents/" + quote(inactive.strip(), safe=""))
            if deactivation is not None:
                st.json(deactivation)
        else:
            st.warning("문서 ID를 입력하세요.")
    docs = show_request("GET", "/documents")
    if docs is not None:
        st.dataframe(docs)
    history = show_request("GET", "/pipeline/runs")
    if history is not None:
        st.dataframe(history)


def evaluation_tab():
    st.caption("검색 근거 커버리지는 도구별 Top-5 합집합에 모든 기준 근거가 포함된 답변 가능 문항의 비율입니다.")
    st.caption("정확도·실패율은 전체 문항 기준, 거부 정확도는 답변 불가 문항 기준입니다. 빈 분모는 미정입니다.")
    runs = show_request("GET", "/evaluations")
    if runs:
        datasets = {run["dataset_sha"]: run["result"] for run in runs}
        dataset_sha = st.selectbox(
            "평가 데이터셋 버전", list(datasets),
            format_func=lambda sha: f"{datasets[sha].get('dataset_id', 'dataset')} "
                                    f"v{datasets[sha].get('dataset_version', '?')} · {sha[:12]}",
        )
        comparable, _ = select_evaluation(runs, dataset_sha)
        run_ids = [run["id"] for run in comparable]
        run_id = st.selectbox("평가 실행", run_ids, index=len(run_ids) - 1,
                              key=f"evaluation_run_{dataset_sha}")
        _, selected = select_evaluation(comparable, dataset_sha, run_id)
        rows = [
            {"run": run["id"], "profile": run["result"].get("profile"),
             **{k: v for k, v in run["result"]["metrics"].items() if not isinstance(v, dict)}}
            for run in comparable
        ]
        st.dataframe(rows)
        if any(row.get("answer_accuracy") is not None for row in rows):
            st.line_chart(rows, x="run", y=["answer_accuracy", "evidence_accuracy"])
        st.subheader(f"선택 평가 실행 #{run_id}")
        st.json(selected["result"]["metrics"])
        st.json(selected["result"]["items"])
    elif runs is not None:
        st.info("evaluate.py를 실행하고 새로고침하세요.")
    traces = show_request("GET", "/traces")
    if traces:
        trace = st.selectbox("Trace 선택", [row["trace_id"] for row in traces])
        st.json(next(row["result"] for row in traces if row["trace_id"] == trace))


def main():
    st.set_page_config(page_title="Safety Agent Lab", layout="wide")
    st.title("산업안전 AI Agent (교육용)")
    mode = os.getenv("LAB_MODE", "OFFLINE").strip().upper()
    data = os.getenv("LAB_DATA", "synthetic").strip().lower()
    st.caption(f"{mode} · 데이터 {data} · 실제 산업안전 판단 및 작업 허가 용도로 사용할 수 없습니다.")
    tabs = st.tabs(["AI Agent", "DataOps", "LLMOps"])
    for tab, render in zip(tabs, (agent_tab, data_tab, evaluation_tab), strict=True):
        with tab:
            render()


if __name__ == "__main__":
    main()
