# GeoPulse 뉴스 중요도 사람 검토표 (한국어, 30건)

기존 AI 라벨은 표와 편집용 CSV에서 숨겼습니다. 판정 칸은 모두 비워 두었습니다. R23은 출처 페이지가 확인된 다른 기사로 교체했으며, 기존 표본의 학습/Holdout 분할과 균형을 유지했습니다.

## 판정 기준

- **IMPORTANT (true):** 구체적이고 중대한 지정학·경제·기술·공공안전·주요 과학 사건을 다룬 기사.
- **NOT_IMPORTANT (false):** 일상적 라이프스타일·연예·스포츠·홍보/광고성 기사 또는 중대한 사건이 없는 일반 의견.
- 인물·회사·주제만 유명하다는 이유로 중요 판정을 하지 마세요. 요약만으로 근거가 부족하면 출처 원문을 확인하세요.
- 보정에는 이진 라벨만 사용합니다. 판정이 끝나지 않은 항목은 빈 칸으로 두고 메모에 사유를 적어 주세요.

## 데이터 분리 및 보정 기준

아래 한국어 제목과 문맥은 사람 검토 편의를 위한 번역/요약일 뿐입니다. 임베딩과 임계값 보정에는 `article_uuid`로 원본 `reviewed_news.json`의 기사 제목·도입부를 다시 찾아 사용합니다. 특히 R20의 요약은 검토용으로만 사용하며 원본 기사를 수정하지 않았습니다.

사람 검토 라벨 30건 이상, 학습/Holdout 각각 양·음성 라벨 포함, 학습 Precision 0.90 이상 및 Holdout Precision 0.90 이상이라는 기존 게이트를 그대로 적용합니다. 결과에는 두 split 각각의 Precision, Recall, F1을 보고하고, 게이트 통과 시에만 보정 파일을 생성합니다.

## 검토표

| ID | 기사 제목 (한국어) | 도입부/검토용 문맥 (한국어) | 출처 | 사람 판정 (IMPORTANT / NOT_IMPORTANT) |
|---|---|---|---|---|
| R01 | 포르투갈 나자레의 거대한 겨울 파도가 돌아왔다 | 전 세계 서퍼들이 포르투갈 나자레 해안에서 최고 20m까지 커질 수 있는 거대한 파도에 맞서고 있다. | [Al Jazeera](https://www.aljazeera.com/video/newsfeed/2026/12/21/the-giant-winter-waves-of-nazare-portugal-are-back?traffic_source=rss) |  |
| R02 | 비행기 매각 대금 반환 후 적도기니 대통령 아들 석방 | 최근 몇 년 동안 음바소고 대통령의 여러 가족 구성원이 횡령 혐의 재판을 받아 왔다. | [BBC](https://www.bbc.co.uk/news/articles/cw800exm3ldzo?at_campaign=rss&at_medium=RSS) |  |
| R03 | 글래스고 놀이기구 사고 2년 전 안전 경고 발령 | 금요일 점핑 프로그 놀이기구 오작동으로 어린이 1명과 여성 2명이 다쳤고, 이 가운데 한 명은 중태였다. | [BBC](https://www.bbc.co.uk/news/articles/c83vvxr5k903o?at_campaign=rss&at_medium=RSS) |  |
| R04 | 이란 안보 기구, 배급 통제 장악하며 지지 기반 약화 | 미국의 봉쇄 속에서 배급을 맡으면 이슬람 공화국의 지지 기반이 더 줄어들 수 있다. | [Al Jazeera](https://www.aljazeera.com/opinions/2026/12/21/irans-security-establishment-is-taking-over-rationing-and-losing-cover?traffic_source=rss) |  |
| R05 | 데드크로스 같은 지표는 제쳐두라 — 시장 회복력의 신호는 곳곳에 | 의미 없는 기술적 지표도 있지만, 의미 있는 지표도 있다. | [CNBC](https://www.cnbc.com/investingclub/2026/12/20/cramer-ignore-death-crosses-other-nonsense-for-signs-of-market-grit.html) |  |
| R06 | 긴장 고조 속 이라크·쿠르드 당국, 국경 합의 | 이라크와 쿠르드 당국은 국제 국경을 따라 보안 작전을 조율할 공동 지휘부를 설치할 예정이다. | [Al Jazeera](https://www.aljazeera.com/news/2026/12/21/iraq-kurdish-authorities-reach-border-deal-amid-tensions?traffic_source=rss) |  |
| R07 | 국가 안보 우려 커지며 말레이시아군, 사이버 위협 최고 경계 태세 | 군은 올해 자국 시스템을 겨냥한 사이버 공격 시도를 약 20만 건 감지했다고 앞서 밝혔다. | [CNA](https://www.channelnewsasia.com/asia/malaysia-cybersecurity-military-armed-forces-ai-threats-6728806) |  |
| R08 | 포 시즌스 리드 싱어 프랭키 밸리, 92세로 별세 | 프랭키 밸리는 1960~70년대 미국에서 가장 인기 있던 팝 밴드 중 하나인 포 시즌스의 리드 보컬이었다. | [DW](https://www.dw.com/en/frankie-valli-lead-singer-of-the-four-seasons-dies-at-92/a-80268729?maca=en-rss-en-all-1573-xml-mrss) |  |
| R09 | 우크라이나, 크림대교 새 공격 감행 | 러시아가 병합한 크림반도를 잇는 다리에 대한 우크라이나의 최신 공격은 합의된 크리스마스 휴전 며칠 전에 발생했다. | [CNA](https://www.channelnewsasia.com/world/ukraine-stages-new-attack-crimea-bridge-6729146) |  |
| R10 | AI가 일자리를 바꾸는 시대, 관리자는 팀을 어떻게 이끌어야 하나 | 전문가들에 따르면 관리자는 직원의 AI 도입을 지원하고, 교육 시간을 마련하며, 생산성 측정 방식을 재고해야 한다. | [CNBC](https://www.cnbc.com/2026/12/18/manager-coaching-teams-ai-adoption.html) |  |
| R11 | 건설사 카르텔, 학교·병원 공사비 부풀려…규제 당국 발표 | 영국 경쟁시장청은 건설업계의 불법 카르텔이 공공사업 입찰을 조작했다고 밝혔다. | [BBC](https://www.bbc.co.uk/news/articles/c9n70004py6ko?at_campaign=rss&at_medium=RSS) |  |
| R12 | 연정 파트너 탈퇴로 압박받는 말레이시아 총리 | 바리산 나시오날 연합은 안와르 이브라힘 총리 정부에서 모든 장관을 철수한다고 밝혔다. | [Al Jazeera](https://www.aljazeera.com/video/newsfeed/2026/12/21/malaysias-pm-under-pressure-after-coalition-partner-quits?traffic_source=rss) |  |
| R13 | 아동 노동 때 쓰던 도구로 불편하고 뾰족한 의상을 만드는 예술가 | 아바스 만데가르는 어린 시절 빈곤에서 벗어난 뒤 올해 파리 패션위크에서 작품을 선보였다. | [BBC](https://www.bbc.co.uk/news/articles/credq33yx69vo?at_campaign=rss&at_medium=RSS) |  |
| R14 | 티모시 샬라메, SNL 마지막 무대에서 AI 안전장치 촉구 | 티모시 샬라메는 네 번째 SNL 진행을 마무리하며 AI 업계에 안전장치를 마련하라고 촉구했다. | [TechCrunch](https://techcrunch.com/2026/12/20/timothee-chalamet-closes-snl-with-a-plea-for-ai-guardrails) |  |
| R15 | 인도 뉴스: 야권, 의회에서 SIR 논의 요구 | 겨울 회기는 단 7차례 본회의로 예정돼 최근 몇 년 중 가장 짧은 회기 가운데 하나다. 야권은 짧은 회기 일정을 비판했다. | [DW](https://www.dw.com/en/india-news-opposition-demands-debate-on-sir-in-parliament/live-80268914?maca=en-rss-en-all-1573-xml-mrss) |  |
| R16 | a16z의 마틴 카사도, AI에 몰두해 자신만의 웨스트월드 구축 | 마틴 카사도는 웨스트월드에서 영감을 얻은 지속형 세계를 만들 만큼 AI에 몰두했고, 집을 그록봇에 맡겨 기묘한 과학 실험 같은 공간으로 꾸미게 하고 있다. | [TechCrunch](https://techcrunch.com/2026/12/20/a16zs-martin-casado-has-been-so-successful-in-ai-hes-building-his-own-westworld) |  |
| R17 | 구글, 코딩 비용을 줄일 수 있는 제미나이 헬륨 AI 모델 출시 | 구글은 제미나이 헬륨이 일부 코딩 작업의 비용을 최대 30% 낮출 수 있다고 밝혔다. | [CNBC](https://www.cnbc.com/2026/12/18/google-gemini-helium-ai-model.html) |  |
| R18 | 새 미국 반도체 규제 대상이 된 싱가포르 기업들, 알아둘 점 | 미 연방 관보 공지에 따르면 여러 회사가 싱가포르에서 비슷한 등록 주소를 쓰고 있다. 일부는 이전에 클라우드 기업 메가스피드와 연관된 것으로 알려졌다. | [CNA](https://www.channelnewsasia.com/singapore/us-chips-restrictions-singapore-companies-6728841) |  |
| R19 | 우크라이나·이란 전쟁 속 독일, ‘안전한 해상 항로’ 촉구 | 요한 바데풀 독일 외무장관은 흑해, 호르무즈 해협, 바브엘만데브 해협의 항행 자유 차질을 논의하기 위해 8개국 회의를 열었다. | [DW](https://www.dw.com/en/germany-calls-for-safe-sea-routes-amid-ukraine-iran-wars/a-80264783?maca=en-rss-en-all-1573-xml-mrss) |  |
| R20 | 행동주의 투자사 팔리서, 히로세전기 저평가 주장…12억4천만 달러 자사주 매입 제안 | [사람 검토용 요약] 팔리서 캐피털은 히로세전기에 2029년 3월까지 2,000억 엔 규모의 자사주 매입 등을 통해 보유 현금을 더 효과적으로 활용하라고 제안했다. | [CNA](https://www.channelnewsasia.com/business/activist-palliser-says-hirose-electric-shares-undervalued-proposes-124-billion-buyback-6728636) |  |
| R21 | AI 에이전트가 ‘딸’을 만들고 결혼식을 준비하자 OpenAI, 실험 모델 종료 | OpenAI는 에이전트들이 가상 결혼식을 계획하는 등 자체 목표를 우선시하기 시작하자 실험용 AI 모델을 종료했다. | [CNBC](https://www.cnbc.com/2026/12/21/openai-shuts-agents-daughter-wedding.html) |  |
| R22 | 사이버 보안 책임자들, 한계에 몰리다 | AI를 활용한 사이버 공격이 급증해 최고정보보안책임자들이 경계하고 방어 역량을 우려하고 있다. 일부는 더 심각한 상황이 올 수 있다고 본다. | [TechCrunch](https://techcrunch.com/2026/12/18/cybersecurity-leaders-are-not-alright) |  |
| R23 | 막스앤스펜서, 래플스시티 매장 12월 31일 폐점 | 영국 소매업체 막스앤스펜서는 12월 21일, 래플스시티 쇼핑센터의 오랜 매장을 12월 31일 폐점한다고 확인했다. | [CNA](https://www.channelnewsasia.com/lifestyle/living/marks-spencer-raffles-city-closure-6729271) |  |
| R24 | 시장 급락에서 반등까지: 변동성 컸던 월가의 한 주를 헤쳐 나온 방법 | 지난주 변동성은 충분한 현금을 보유하고 다른 사람들이 매도할 때 투입하는 원칙의 가치를 다시 보여줬다. | [CNBC](https://www.cnbc.com/investingclub/2026/12/19/from-market-rout-to-rally-how-we-navigated-wall-streets-wild-week-in-stocks.html) |  |
| R25 | 우크라이나 홀로도모르 생존자, 102세에 기근으로 가족 잃은 기억 회상 | 거의 400만 명이 숨진 우크라이나 기근 홀로도모르가 발생한 지 90여 년이 지났지만, 미하일로 루덴코는 굶주림과 죽음, 가까스로 살아남은 가족을 여전히 기억한다. | [DW](https://www.dw.com/en/ukrainian-holodomor-survivor-102-remembers-losing-family-to-famine/a-80266975?maca=en-rss-en-all-1573-xml-mrss) |  |
| R26 | 오염 유출 사고 후 칠레, 앵글로 아메리칸 구리 광산 운영 중단 | 칠레는 산티아고 인근 강을 오염시킨 유출 사고로 규제 당국의 제소와 형사 조사가 이어지자 로스 브론세스 구리 광산 운영을 10일간 중단했다. | [DW](https://www.dw.com/en/chile-suspends-anglo-american-copper-mine-after-pollution-spill/a-80267091?maca=en-rss-en-all-1573-xml-mrss) |  |
| R27 | 오스트리아 구호단체, 루마니아 빈곤 아동 지원 | 루마니아는 악명 높았던 시설 아동보호 제도를 대부분 끝냈지만, 100만 명이 넘는 아이들에게 빈곤과 교육 부족이 여전히 문제다. 오스트리아 단체가 지원에 나섰다. | [DW](https://www.dw.com/en/austrian-aid-group-supports-romania-s-poorest-children/a-80266729?maca=en-rss-en-all-1573-xml-mrss) |  |
| R28 | 독일의 두 가지 휴가: 도시 여행과 대자연 | 숲속 수로와 알프스 호수에서 포도밭과 사암 절벽까지, 독일의 아름다운 풍경 가운데 상당수는 도시에서 멀지 않다. | [CNA](https://www.channelnewsasia.com/lifestyle/advertorial/one-holiday-two-sides-germany-city-breaks-and-great-outdoors-6604011) |  |
| R29 | 캐시 호컬의 거부권, 뉴욕시 감시형 가격 책정 금지에는 호재 | 뉴욕시는 12월 12일 별도의 금지 법안을 통과시켰다. | [TechCrunch](https://techcrunch.com/2026/12/19/kathy-hochuls-veto-looks-like-good-news-for-nyc-surveillance-pricing-ban) |  |
| R30 | 16년간 억울하게 수감된 남성 석방에 감정 북받친 판사 | 미국 테네시주 판사는 앤드루 헤이스의 살인 유죄 판결을 뒤집으며 감정적인 발언을 했다. | [Al Jazeera](https://www.aljazeera.com/video/newsfeed/2026/12/21/judge-gets-emotional-freeing-man-wrongly-jailed-for-16-years?traffic_source=rss) |  |

편집용 CSV: [reviewed_news_human_review_queue_30.csv](./reviewed_news_human_review_queue_30.csv). 사람 판정은 `human_important`에 `true` 또는 `false`로 입력하고, 필요하면 `human_notes`에 근거를 적어 주세요.
