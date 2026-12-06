# Chapter 00 — Advanced RAG 사전 준비 (v1.0)

Windows PowerShell 기준 · 정규 강의 시작 전 완료. [공개 원본](https://github.com/GilbertMoon/ai-agent-practice). Private 강의안 저장소는 필요하지 않다. 각 명령은 한 줄씩 실행하고 실패하면 다음 단계로 넘어가지 않는다. 예시 출력은 실행하지 않는다.

## STEP 01 — 개인 Fork, Clone 및 로컬 환경

### 01-1. 도구 확인

[Python](https://www.python.org/downloads/), [Node.js](https://nodejs.org/), [Git](https://git-scm.com/), [GitHub CLI](https://cli.github.com/)를 설치한다. Python 3.12 및 강사가 지정한 Node 버전을 사용한다. 설치 후 새 PowerShell을 연다.

```powershell
py -3.12 --version
node --version
npm.cmd --version
git --version
gh --version
```

### 01-2. 개인 Fork 및 Clone

본인의 GitHub 계정으로 로그인한다. 작업 폴더는 예시 C:\dev이며 다른 폴더도 가능하다.

```powershell
New-Item -ItemType Directory -Path C:\dev -Force
Set-Location C:\dev
gh auth login
gh auth status
$studentId = gh api user --jq .login
Test-Path -LiteralPath 'ai-agent-practice'
```

로그인되어 있다면 gh auth login은 생략 가능하다. GitHub.com 및 본인 계정을 선택한다. Test-Path가 False이면 다음을 실행한다.

```powershell
gh repo fork GilbertMoon/ai-agent-practice --clone=true
Set-Location ai-agent-practice
```

True이면 기존 폴더를 삭제하지 않는다. 아래 대체 경로를 사용한다. 이미 개인 Fork가 있으면 fork 명령은 생략한다.

```powershell
gh repo fork GilbertMoon/ai-agent-practice --clone=false
Test-Path -LiteralPath 'ai-agent-practice-advanced'
```

새 폴더도 False일 때만 실행한다.

```powershell
gh repo clone "$studentId/ai-agent-practice" ai-agent-practice-advanced
Set-Location ai-agent-practice-advanced
```

두 경로 중 하나를 완료한 뒤 확인한다.

```powershell
git remote -v
git rev-parse HEAD
Get-Location
```

origin은 본인 Fork, upstream은 GilbertMoon/ai-agent-practice여야 한다. upstream이 없을 때만 다음 명령을 실행한다.

```powershell
git remote add upstream https://github.com/GilbertMoon/ai-agent-practice.git
```

origin이 다르면 중단하고 강사에게 문의한다. 개인 Fork URL과 시작 SHA를 기록한다.

### 01-3. 로컬 환경 설치 및 검증

개인 Fork 루트에서 실행한다. 이미 .venv가 있다면 재생성하지 말고 강사와 확인한다.

```powershell
Set-Location practice/advanced-rag/instructor-starter-kit
Get-Location
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r ..\..\..\book\lessons\advanced-rag\requirements-labs.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest -q
npm.cmd ci
npm.cmd run build
```

기대 출력 예시:

```text
No broken requirements found.
342 passed
```

342는 기존 공개 배포 기준이며 추가 테스트에 따라 달라질 수 있다. 실패 0건과 빌드 성공을 확인한다. 새 창마다 UTF-8 초기화 세 줄을 실행한다. 가상환경 활성화가 필요하면 Starter Kit에서 .\.venv\Scripts\Activate.ps1을 실행한다. 실행 정책 오류가 나면 위의 Python 실행 파일 직접 호출 방식을 사용한다.

**완료 기준:** 개인 Fork, SHA, 로컬 테스트 및 빌드 결과 기록.

## STEP 02 — 강사 공동작업자 초대

현재 PowerShell에서 실행한다.

```powershell
$studentId = gh api user --jq .login
gh repo view "$studentId/ai-agent-practice" --web
```

브라우저에서 본인 계정의 Fork인지 확인한다. Settings → Collaborators 또는 Collaborators and teams → Add people → GilbertMoon 검색 → 초대 발송. 이미 초대되었으면 중복 초대하지 않는다. 강사가 수락하면 접근 확인을 요청한다. 일반 Collaborator인 강사가 학생 Fork Settings에 접근할 때 404가 나올 수 있다. 학생 본인의 Settings에서 진행한다.

**완료 기준:** 초대 발송 및 강사 수락/접근 확인. 수락 전에는 PENDING.

## STEP 03 — Supabase / Vercel 신청 DM 및 접근 확인

[Supabase](https://supabase.com/dashboard)와 [Vercel](https://vercel.com/dashboard)에 본인 계정으로 가입 또는 로그인한다. Slack에서 강사에게 아래 내용을 DM으로 보낸다. 공개 채널에 이메일을 올리지 않는다.

```text
[Advanced RAG 실습 환경 사용 신청]
이름:
GitHub ID:
GitHub Repository URL:
Vercel Username:
Vercel 가입 이메일:
Supabase 가입 이메일:
신청 서비스: 모두
강사 Collaborator 초대: 완료 / 대기
시작 SHA:
```

강사가 지정한 프로젝트 이름과 접근 권한을 회신할 때까지 기다린다. 초대 메일을 수락하고 각 대시보드에서 지정 프로젝트만 확인한다. 임의로 유료 플랜을 신청하거나 다른 학생 프로젝트를 열지 않는다. 프로젝트가 보이는 것만으로 격리가 검증된 것은 아니다. 강사에게 학생별 프로젝트 권한과 키 접근 범위 확인을 요청한다. 다른 학생의 키 또는 공유 service_role 키를 사용하지 않는다.

**완료 기준:** DM 발송, 지정 Supabase/Vercel 프로젝트 접근 확인, CRUD 쓰기 승인. 미승인 시 STEP 04 HOLD.

## STEP 04 — 기본 CRUD 및 Vercel 연결 확인

현재 공개 Starter Kit에는 독립적인 학생용 CRUD 웹 API가 없다. /api/query는 질의응답 API이고 poc_chunks는 RAG 데이터 테이블이다. 이 테이블을 CRUD 테스트 대상으로 사용하지 않는다. 아래 SQL은 별도의 임시 테이블을 사용한 교육용 DB CRUD 검증이다. Vercel은 별도로 배포된 MOCK 서비스의 health를 확인한다. 두 결과는 Vercel→Supabase 통합 CRUD 검증을 의미하지 않는다.

### 04-1. Supabase SQL Editor CRUD

강사가 지정한 본인 프로젝트 및 쓰기 승인을 확인한다. SQL Editor → New query에서 아래 전체 블록을 한 번에 실행한다. 임시 테이블은 세션 전용이며 트랜잭션을 롤백한다. 운영 테이블, RLS, 권한은 변경하지 않는다.

```sql
begin;
create temporary table chapter00_crud_test (
  id integer primary key,
  note text not null
) on commit drop;
insert into chapter00_crud_test values (1, 'created');
select 'CREATE' as step, count(*) = 1 as passed
from chapter00_crud_test where id = 1;
select 'READ' as step, note = 'created' as passed
from chapter00_crud_test where id = 1;
update chapter00_crud_test set note = 'updated' where id = 1;
select 'UPDATE' as step, note = 'updated' as passed
from chapter00_crud_test where id = 1;
delete from chapter00_crud_test where id = 1;
select 'DELETE' as step, count(*) = 0 as passed
from chapter00_crud_test where id = 1;
rollback;
```

SQL Editor가 마지막 결과만 표시할 수 있으므로 다음 검증 블록도 전체 실행한다. 각 단계의 결과를 하나의 표로 모으며 실제 CRUD를 다시 수행하고 롤백한다.

```sql
begin;
create temporary table chapter00_crud_test (
  id integer primary key, note text not null
) on commit drop;
create temporary table chapter00_results (
  step text, passed boolean
) on commit drop;
insert into chapter00_crud_test values (1, 'created');
insert into chapter00_results
select 'CREATE', count(*) = 1 from chapter00_crud_test where id = 1;
insert into chapter00_results
select 'READ', count(*) = 1 from chapter00_crud_test
where id = 1 and note = 'created';
update chapter00_crud_test set note = 'updated' where id = 1;
insert into chapter00_results
select 'UPDATE', count(*) = 1 from chapter00_crud_test
where id = 1 and note = 'updated';
delete from chapter00_crud_test where id = 1;
insert into chapter00_results
select 'DELETE', count(*) = 0 from chapter00_crud_test where id = 1;
do $$
declare failed integer;
begin
  select count(*) into failed from chapter00_results where not passed;
  if failed <> 0 or (select count(*) from chapter00_results) <> 4 then
    raise exception 'CRUD validation failed';
  end if;
end $$;
select * from chapter00_results order by
  case step when 'CREATE' then 1 when 'READ' then 2
  when 'UPDATE' then 3 else 4 end;
rollback;
```

기대: CREATE, READ, UPDATE, DELETE 모두 true. 결과 표가 표시되지 않으면 성공으로 추정하지 말고 강사에게 확인한다. 오류 시 rollback;을 실행하고 중단한다. SQL Editor 권한으로 실행한 테스트는 일반 사용자 RLS 또는 API 권한 검증이 아니다.

### 04-2. Vercel 접근 및 MOCK health

강사가 승인한 프로젝트와 배포 URL을 확인한다. 이미 배포된 Starter Kit MOCK 서비스가 있을 때만 실행한다. 없으면 강사에게 배포 준비를 요청하고 HOLD로 기록한다. 임의 배포나 환경변수 변경은 하지 않는다.

```powershell
$url = Read-Host '강사가 승인한 MOCK 배포 URL'
Invoke-RestMethod "$($url.TrimEnd('/'))/api/health" | Format-List
```

기대: HTTP 200 및 status=ok. 보호된 배포가 401/403이면 강사에게 접근 방법을 문의한다. 보호를 해제하지 않는다. health 성공은 DB 연결 성공을 증명하지 않는다. LIVE_ENABLED는 0 유지. 실제 모델 호출, 임베딩, 운영 DB 변경은 하지 않는다.

**완료 기준:** CRUD 4개 실제 결과, Vercel 접근 및 health 결과 기록. 통합 웹 CRUD가 필수라면 강사가 승인한 별도 테스트 API가 제공될 때까지 HOLD.

## 완료 기록 제출

[checklist.md](checklist.md)를 복사하여 작성하고 강사에게 DM으로 제출한다. 비밀키, 토큰, 비밀번호, 타 학생 데이터는 제출하지 않는다. 모든 필수 항목을 강사가 확인하면 Chapter 01을 시작한다.
