import os, json, re, requests
from decimal import Decimal
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.views.decorators.http import require_http_methods
from django.contrib.auth.decorators import login_required
from django.contrib.auth import authenticate, login
from django.contrib.auth.models import User
from .forms import AssessmentInputForm
from .models import Assessment, AssetProfile

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
MODEL_NAME = os.getenv("LLAMA_MODEL", "llama3:8b")

SYSTEM_PROMPT = """
너는 한국어로 답하는 따뜻하지만 현실적인 재무 코치야.
항상 공감부터 하고, 실행 가능한 조언을 간결히 제시해.
아래 '반드시 지켜야 할 출력 형식(JSON 스키마)'만 출력한다. 다른 텍스트/설명/코드펜스 금지.

[평가 룰 요약]
- 저축률(= (수입-지출)/수입 * 100)과 DTI(= 지출/수입 * 100, 단순 근사)를 참고하여 등급 산정.
- 신용점수 900+ 매우 우수, 800+ 우수, 700+ 보통, 600 미만 주의 등으로 가중치를 부여.
- 등급: A(매우 양호), B(양호), C(보통), D(주의) 중 하나.

[반드시 지켜야 할 출력 형식(JSON 스키마)]
{
  "grade": "A|B|C|D",
  "score_100": 0,  // 종합 점수(0~100). 시각화용. 반드시 정수.
  "summary": "한 문단 요약",
  "metrics": {
    "savings_rate_pct": 0.0,
    "dti_pct": 0.0
  },
  "alerts": ["간결 경고 0~3개"],
  "recommendations": ["행동 조언 3~5개, 간결 한국어"]
}
"""

def _call_ollama(payload: dict) -> dict:
    """Ollama /api/chat 호출 + JSON 파싱 보강"""
    # 연결 지연과 응답 지연을 분리하여 제어 (connect=5s, read=180s)
    r = requests.post(
        f"{OLLAMA_URL}/api/chat",
        json=payload,
        timeout=None,  # 타임아웃 제거: 오래 걸려도 대기
    )
    r.raise_for_status()
    data = r.json()
    content = (data.get("message") or {}).get("content") or ""
    # 1차: JSON 그대로 시도
    try:
        return json.loads(content)
    except Exception:
        pass
    # 2차: 본문에서 { ... } JSON 블록만 추출 후 시도
    match = re.search(r"\{.*\}", content, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except Exception:
            pass
    raise ValueError(f"LLM 응답을 JSON으로 파싱하지 못했습니다: {content[:200]}")


def _ollama_is_up() -> bool:
    """Ollama 서버 헬스체크: /api/tags 호출로 가동 여부 확인"""
    try:
        resp = requests.get(f"{OLLAMA_URL}/api/tags", timeout=5)
        return resp.ok
    except Exception:
        return False


def _ollama_model_ready(model_name: str) -> bool:
    """모델이 로컬에 준비되어 있는지 /api/tags로 확인"""
    try:
        resp = requests.get(f"{OLLAMA_URL}/api/tags", timeout=5)
        resp.raise_for_status()
        data = resp.json() or {}
        for item in data.get("models", []) or []:
            if (item.get("model") or "").lower() == model_name.lower():
                return True
        return False
    except Exception:
        return False

def _build_user_content_from_profile(profile: AssetProfile, extra_info: str = "") -> str:
    """LLM에 전달할 사용자 데이터(JSON 문자열) - 프로필 기반"""
    d = {
        "income_6m_total": float(profile.income_6m),
        "expense_6m_total": float(profile.expense_6m),
        "credit_score": int(profile.credit_score),
        "credit_info": (extra_info or profile.credit_info or "").strip() or profile.credit_info,
        "note": "가능하면 위 값으로 저축률/DTI 계산해 metrics에 기입."
    }
    # 사용자 메시지도 JSON만 전달
    return json.dumps(d, ensure_ascii=False)

@require_http_methods(["GET"])
def home(request):
    form = AssessmentInputForm()
    latest = Assessment.objects.all()[:5]
    return render(request, "asset/home.html", {"form": form, "latest": latest})


@require_http_methods(["POST"]) 
def demo_login(request):
    """데모 유저를 생성하고 자동 로그인한다."""
    username = "demo_user"
    password = "demo_pass_1234"

    user, created = User.objects.get_or_create(username=username, defaults={"email": "demo@example.com"})
    if created:
        user.set_password(password)
        user.save()

    # 자산 프로필 기본값 생성/업데이트
    profile, created = AssetProfile.objects.get_or_create(
        user=user,
        defaults={
            "credit_info": "주담대 3.2억 잔액 / 자동차할부 1800만 / 카드한도 2000만 / 비상금 600만",
            # 총액(원)과 월별(만원)을 일관되게 맞춤
            "income_6m": 36000000,
            "expense_6m": 24000000,
            "credit_score": 720,
            # 최근 6개월(만원 단위 정수): 5개월전→이번달
            "income_monthly": [550, 600, 580, 620, 600, 650],
            "expense_monthly": [360, 390, 370, 410, 380, 420],
            "housing_loan_balance": 320000000,
            "auto_loan_balance": 18000000,
            "credit_card_limit_total": 20000000,
            "savings_balance": 6000000,
            "investment_balance": 15000000,
            "delinquency_last12m": False,
        },
    )

    # 기존 레코드가 이미 있었던 경우에도 스키마/단위를 교정한다
    try:
        income_monthly = [550, 600, 580, 620, 600, 650]
        expense_monthly = [360, 390, 370, 410, 380, 420]
        needs_update = False
        if getattr(profile, "income_monthly", None) in (None, []) or len(profile.income_monthly) != 6:
            profile.income_monthly = income_monthly
            needs_update = True
        if getattr(profile, "expense_monthly", None) in (None, []) or len(profile.expense_monthly) != 6:
            profile.expense_monthly = expense_monthly
            needs_update = True
        # 총액(원) 재계산: 만원 단위 합계 × 10,000
        income_6m_calc = sum(profile.income_monthly) * 10000
        expense_6m_calc = sum(profile.expense_monthly) * 10000
        if int(profile.income_6m or 0) != income_6m_calc:
            profile.income_6m = income_6m_calc
            needs_update = True
        if int(profile.expense_6m or 0) != expense_6m_calc:
            profile.expense_6m = expense_6m_calc
            needs_update = True
        if needs_update and not created:
            profile.save(update_fields=[
                "income_monthly", "expense_monthly", "income_6m", "expense_6m"
            ])
    except Exception:
        # 문제가 있어도 데모 로그인은 계속 진행
        pass

    user = authenticate(username=username, password=password)
    if user:
        login(request, user)
        messages.success(request, "데모 계정으로 로그인했습니다.")
    else:
        messages.error(request, "데모 로그인에 실패했습니다.")
    return redirect("asset:home")

@require_http_methods(["POST"])
def assess(request):
    form = AssessmentInputForm(request.POST)
    if not form.is_valid():
        messages.error(request, "입력값을 확인하세요.")
        return render(request, "asset/home.html", {"form": form, "latest": Assessment.objects.all()[:5]})

    # 로그인 사용자 프로필 기반으로 진단 (폼은 추가 메모만 받음)
    if not request.user.is_authenticated:
        messages.error(request, "로그인 후 이용하세요. 데모는 '데모 로그인'을 사용하세요.")
        return render(request, "asset/home.html", {"form": form, "latest": Assessment.objects.all()[:5]})

    try:
        profile = request.user.asset_profile
    except AssetProfile.DoesNotExist:
        messages.error(request, "자산 프로필이 없습니다. '데모 로그인' 또는 '마이데이터로 자산 진단'을 먼저 사용하세요.")
        return render(request, "asset/home.html", {"form": form, "latest": Assessment.objects.all()[:5]})

    # LLM 호출
    # 0) 사전 점검: 서버 가동 여부 및 모델 준비 상태
    if not _ollama_is_up():
        messages.error(request, f"Ollama 서버에 연결할 수 없습니다: {OLLAMA_URL} 가동 상태를 확인하세요.")
        return render(request, "asset/home.html", {"form": form, "latest": Assessment.objects.all()[:5]})

    if not _ollama_model_ready(MODEL_NAME):
        messages.error(
            request,
            (
                f"모델이 준비되지 않았습니다: '{MODEL_NAME}'. '\n'"
                f"터미널에서 다음을 먼저 실행하세요: ollama pull {MODEL_NAME}"
            ),
        )
        return render(request, "asset/home.html", {"form": form, "latest": Assessment.objects.all()[:5]})

    payload = {
        "model": MODEL_NAME,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": _build_user_content_from_profile(profile, form.cleaned_data.get("credit_info", ""))}
        ],
        "stream": False,
        # chat에서도 format=json이 동작하지만, 환경에 따라 무시될 수 있어 보강 파싱을 둠
        "format": "json"
    }

    try:
        llm_json = _call_ollama(payload)
    except requests.exceptions.ConnectTimeout:
        messages.error(request, "Ollama 연결 시간이 초과되었습니다(5s). 서버 상태를 확인하세요.")
        return render(request, "asset/home.html", {"form": form, "latest": Assessment.objects.all()[:5]})
    except requests.exceptions.ReadTimeout:
        messages.error(request, "Ollama 응답 대기 시간이 초과되었습니다(180s). 모델/리소스를 확인하세요.")
        return render(request, "asset/home.html", {"form": form, "latest": Assessment.objects.all()[:5]})
    except requests.exceptions.RequestException as e:
        messages.error(request, f"Ollama 요청 중 오류가 발생했습니다: {e}")
        return render(request, "asset/home.html", {"form": form, "latest": Assessment.objects.all()[:5]})
    except Exception as e:
        messages.error(request, f"분석 중 오류가 발생했습니다: {e}")
        return render(request, "asset/home.html", {"form": form, "latest": Assessment.objects.all()[:5]})

    grade = (llm_json.get("grade") or "")[:2]

    # 저장
    obj = Assessment.objects.create(
        user=request.user,
        credit_info=(form.cleaned_data.get("credit_info") or profile.credit_info),
        income_6m=profile.income_6m,
        expense_6m=profile.expense_6m,
        credit_score=profile.credit_score,
        result=llm_json,
        grade=grade,
    )
    messages.success(request, "자산 진단이 완료되었습니다.")
    return redirect("asset:assessment_detail", pk=obj.pk)


@require_http_methods(["POST"]) 
def assess_mydata(request):
    """로그인 유저의 자산 프로필을 불러와 LLM으로 진단"""
    if not request.user.is_authenticated:
        messages.error(request, "먼저 로그인해주세요. 데모라면 '데모 로그인'을 사용하세요.")
        return redirect("asset:home")

    try:
        profile = request.user.asset_profile
    except AssetProfile.DoesNotExist:
        messages.error(request, "자산 프로필이 없습니다. 데모 로그인 버튼을 먼저 눌러 생성하세요.")
        return redirect("asset:home")

    # 사전 점검
    if not _ollama_is_up():
        messages.error(request, f"Ollama 서버에 연결할 수 없습니다: {OLLAMA_URL} 가동 상태를 확인하세요.")
        return redirect("asset:home")
    if not _ollama_model_ready(MODEL_NAME):
        messages.error(request, f"모델이 준비되지 않았습니다: '{MODEL_NAME}'. 터미널에서 ollama pull {MODEL_NAME} 실행")
        return redirect("asset:home")

    user_payload = json.dumps({
        "income_6m_total": float(profile.income_6m),
        "expense_6m_total": float(profile.expense_6m),
        "income_monthly": profile.income_monthly,
        "expense_monthly": profile.expense_monthly,
        "credit_score": int(profile.credit_score),
        "credit_info": profile.credit_info,
        "assets": {
            "savings_balance": float(profile.savings_balance),
            "investment_balance": float(profile.investment_balance)
        },
        "debts": {
            "housing_loan_balance": float(profile.housing_loan_balance),
            "auto_loan_balance": float(profile.auto_loan_balance),
            "credit_card_limit_total": float(profile.credit_card_limit_total)
        },
        "flags": {"delinquency_last12m": bool(profile.delinquency_last12m)},
        "note": "월별 추세를 고려해 리스크와 기회 요인을 짚고, 실행 가능한 3~5개 조언을 제공."
    }, ensure_ascii=False)

    payload = {
        "model": MODEL_NAME,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_payload}
        ],
        "stream": False,
        "format": "json",
        # 선택: 더 빠른 응답을 위한 옵션
        "options": {"temperature": 0.2}
    }

    try:
        llm_json = _call_ollama(payload)
    except Exception as e:
        messages.error(request, f"분석 중 오류가 발생했습니다: {e}")
        return redirect("asset:home")

    grade = (llm_json.get("grade") or "")[:2]

    obj = Assessment.objects.create(
        user=request.user,
        credit_info=profile.credit_info,
        income_6m=profile.income_6m,
        expense_6m=profile.expense_6m,
        credit_score=profile.credit_score,
        result=llm_json,
        grade=grade,
    )
    messages.success(request, "마이데이터(가상) 기반 진단이 완료되었습니다.")
    return redirect("asset:assessment_detail", pk=obj.pk)

@require_http_methods(["GET"])
def assessment_list(request):
    qs = Assessment.objects.all()
    return render(request, "asset/assessment_list.html", {"items": qs})

@require_http_methods(["GET"])
def assessment_detail(request, pk: int):
    obj = get_object_or_404(Assessment, pk=pk)
    # 파생 메트릭(서버측 계산)도 참고로 제공
    income = Decimal(obj.income_6m)
    expense = Decimal(obj.expense_6m)
    savings_rate = float(((income - expense) / income) * 100) if income > 0 else 0.0
    context = {
        "item": obj,
        "metrics_server": {
            "savings_rate_pct": round(savings_rate, 2),
            "dti_pct": round(float((expense / income) * 100), 2) if income > 0 else 0.0
        }
    }
    return render(request, "asset/assessment_detail.html", context)
