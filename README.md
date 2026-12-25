# 대구·경북 9개 도시 버스 정적 자료

국토교통부의 [전국 버스정류장 위치정보](https://www.data.go.kr/data/15067528/fileData.do)와 [버스노선정보](https://www.data.go.kr/data/15098529/openapi.do)를 도시별 SQLite로 가공한 비공식 자료입니다. 재사용 시 원자료 제공 기관과 가공 사실을 밝혀 주세요. 차량 위치나 실시간 도착 예측, 개인 저장 자료는 포함하지 않습니다.

## 자료 범위

| 도시 | 파일명 | 도시코드 | 기초 정류장 수 |
|---|---|---|---:|
| 대구 | daegu.sqlite | 22 | 5,916 |
| 포항 | pohang.sqlite | 37010 | 2,051 |
| 구미 | gumi.sqlite | 37050 | 2,189 |
| 경산 | gyeongsan.sqlite | 37100 | 4,633 |
| 경주 | gyeongju.sqlite | 37020 | 1,968 |
| 안동 | andong.sqlite | 37040 | 2,346 |
| 김천 | gimcheon.sqlite | 37030 | 1,493 |
| 영천 | yeongcheon.sqlite | 37070 | 2,201 |
| 영주 | yeongju.sqlite | 37060 | 884 |

- `seeds/`는 2026-11-09 정류장 위치정보 CSV 중 도시코드와 관리 주체를 확인한 23,681행입니다. 영주는 TSBIS 관리분만 포함합니다. 원본 CSV SHA-256은 `ed0d652469aa0983241a2fff73237b1aa4893955bbfe09511b8f1399d1d8f5ba`입니다. 정류장 원본을 교체할 때 관리 주체, 도시코드, 표본, 건수와 해시를 함께 검토합니다.
- 매회 경유 목록의 정류장 ID를 기초 자료와 합칩니다. 같은 도시·ID의 정류장은 노선의 현재 명칭과 기초 자료의 좌표·모바일 번호를 사용합니다. 경유에만 있는 ID는 경유 좌표를 사용합니다. 같은 지점이라도 도시가 다른 ID를 합치지 않습니다. 기초 자료에만 남은 정류장도 검색 가능하므로 검색 결과가 현재 운행을 보장하지 않습니다.
- 포항은 [기존 정적 저장소](https://github.com/Junhyuk/pohang-bus-data)의 이번 회차 공개 파일을 검증하고 v2로 변환합니다. 기존 저장소를 수정하거나 포항 노선을 중복 호출하지 않습니다. 나머지 8개 도시는 노선 목록과 노선별 경유 전체 페이지를 순차 조회합니다. 목록의 운행 시간·간격이 없으면 빈 값으로 두고 추가 상세 조회를 생략합니다.
- 위도와 경도는 두 순서를 검사해 위도 34.5–38, 경도 127.5–130.5 범위에서만 채택합니다. 확인할 수 없으면 두 열을 모두 NULL로 둡니다. 좌표가 없어도 경유 순서는 유지합니다.

## 다운로드와 형식

[latest.json](https://raw.githubusercontent.com/Junhyuk/daegu-gyeongbuk-bus-data/main/latest.json)의 `schema_version`은 2입니다. 초기 배포 전에는 `cities`가 비어 있습니다. 이후 `cities[slug]`에서 도시별 파일 정보를 확인합니다. 각 도시의 태그가 다를 수 있습니다.

```text
https://github.com/Junhyuk/daegu-gyeongbuk-bus-data/releases/download/{tag}/{slug}.sqlite
```

1. `catalog_kind=full`, `namespace=tago`, 문자열 `city_code`, UTC 태그 `vYYYYMMDD-HHMMSS`와 크기 `size_bytes`를 확인합니다. 도시당 파일 상한은 64 MiB입니다.
2. 임시 파일의 SHA-256을 `sha256`과 대조합니다. 읽기 전용으로 열어 `PRAGMA user_version=2`, `quick_check`, 스키마, 도시 메타데이터와 `content_sha256`을 확인합니다. `stop_count`, `route_count`, `occurrence_count`가 각각의 실제 행 수와 일치해야 합니다.
3. 동일한 논리 해시라면 재설치하지 않습니다. `verified_at`은 마지막 정상 확인 회차의 시작 시각, `changed_at`은 현 내용을 처음 게시한 회차의 시작 시각입니다. 두 값은 UTC Unix 초 단위입니다. 수집 시각과 자료 시행일은 다를 수 있습니다. 교체 실패 시 그 도시의 정상 파일을 유지합니다.

| 테이블 | 열 순서 |
|---|---|
| metadata | city, namespace, content_sha256, city_code |
| route | route_index, route_id, number, name, start_name, end_name, first_time, last_time, interval_minutes, route_type, stop_count |
| occurrence | route_id, position, variant_id, sequence, stop_id, name, latitude, longitude |
| stop | id, name, lat, lon, ars |

`route_index`와 노선 내 `position`은 0부터 시작하며 `sequence`는 원자료 순번입니다. 동일 노선의 같은 정류장 반복 방문을 보존합니다. `variant_id`는 노선 ID입니다. 노선 번호와 명칭은 고유하지 않습니다. 구미처럼 한글과 하이픈이 포함된 노선 ID도 그대로 사용합니다. 모바일 번호 `ars`의 앞자리 0을 유지합니다. 첫차·막차는 HH:mm 형식이며 첫차와 같은 막차는 NULL입니다.

`catalog.py`의 `records`는 도시별로 정렬한 노선, 경유, 정류장과 버전 및 도시 식별자를 JSON으로 직렬화해 논리 SHA-256을 계산합니다. 시각은 제외합니다. `history/{tag}.json`에는 변경된 도시별 직전 태그와 노선·경유·정류장 추가, 삭제, 변경 ID가 기록됩니다. 경유 변경은 노선 ID로 표시합니다. 원자료에서 사라진 노선을 폐선으로 단정할 수 없습니다.

## 운영

Python 3.10 이상과 표준 라이브러리로 오프라인 검사를 실행합니다.

```sh
python3 -B -m unittest -v
```

[Actions](https://github.com/Junhyuk/daegu-gyeongbuk-bus-data/actions/workflows/catalog.yml)는 매주 화요일·금요일 15시 KST에 예약됩니다. 대기열에 따라 실제 실행이 늦어질 수 있습니다. 운영 저장소의 Actions Secret `TAGO_SERVICE_KEY`에 디코딩 키를 설정합니다. 수집 단계만 이 값을 사용합니다. 키, 요청 URL, 응답 전문을 커밋하거나 로그에 남기지 않습니다. 발행에는 GitHub Actions의 Releases 작성과 main 브랜치 커밋 권한이 필요합니다.

| 수동 모드 | 동작 |
|---|---|
| offline | 기본값. 네트워크 없이 합성 응답과 기초 파일로 검사 |
| probe | 9도시별 노선 목록 첫 행의 식별자와 번호 확인. 재시도 없이 최대 9회, 파일 생성·배포 없음. 경유·도착·차량 위치는 확인하지 않음 |
| adopt | 최초 공개 Release의 9개 SQLite와 latest.json을 내려받아 검증하고 포인터와 이력을 한 커밋으로 반영. 추가 수집 없음 |
| publish | 미확인 도시 수집, 기존 공개본과 대조, 변경 도시만 발행. 최초 배포는 9개 모두 성공해야 함 |
| smoke | 실데이터 전체 수집과 로컬 파일 검증 후 폐기. 이미 성공한 도시도 재호출하므로 할당량 확인 필요 |

최초 `adopt`는 기존 포인터가 비어 있는 경우에만 허용합니다. 먼저 24시간 이내에 같은 회차로 검증한 공개 Release를 만듭니다. 자산은 `latest.json`과 위 9개 SQLite 파일로 한정합니다. Actions에서 `mode=adopt`와 해당 Release의 `tag`를 지정합니다. 초기 포인터가 없으면 예약 수집은 실행하지 않습니다.

- 예약 회차에 포항 공개본이 늦으면 최대 30분간 확인합니다. 포항이 준비되지 않아도 나머지 도시를 계속 처리합니다. 성공한 도시는 같은 회차의 `publish`에서 다시 호출하지 않습니다.
- 단일 연결을 재사용하며 최소 0.5초 간격으로 요청합니다. 페이지당 300행, 목록별 최대 20페이지입니다. 한 실행의 요청 상한은 재시도 포함 3,500회이며 그중 재시도는 최대 32회입니다. 이 값은 수집기 자체 제한입니다. 서비스의 실제 승인 한도와 공유 키 사용량을 따로 확인합니다. 인증 거절과 일일 한도 초과 시 후속 호출을 중단합니다.
- 페이지 번호·크기·총건수·수신 건수, 순번, 중복 ID, 정류장 누락을 검사합니다. 빈 경유는 올바른 페이지의 명시적 0건만 인정합니다. 기존 노선 ID 유지율이나 전체 경유·정류장 수가 80% 미만이거나 유지 노선의 경유 수가 50% 미만이면 그 도시의 갱신을 보류합니다. 실제 개편인지 원자료와 비교한 뒤 정책 변경을 검토합니다.
- 동일 내용은 기존 파일과 태그를 유지하고 확인 시각만 갱신합니다. 변경된 파일은 새 태그에 게시하고 다시 내려받아 검증한 후 포인터를 갱신합니다. 수집 또는 검증이 실패한 도시는 직전 항목을 유지하며, 정상 도시를 반영한 뒤 작업을 실패로 표시합니다. 배포 또는 push 실패 시 원격 포인터는 유지됩니다.
- 공개 파일을 덮어쓰거나 삭제하지 않습니다. 잘못된 공개본은 예약을 중단하고 원인을 수정한 뒤 새 회차의 검증된 정상본으로 교체합니다. 앱은 정상 교체 전까지 마지막 정상본이나 번들을 사용해야 합니다.
