import argparse
import json
import os
from copy import deepcopy

from dotenv import load_dotenv

from pipeline.analysis_progress import AnalysisProgress
from pipeline.integrity import (
    ArtifactIntegrityError,
    build_run_manifest,
    load_collected_news,
    validate_run_artifacts,
    verify_manifest_against_disk,
)
from pipeline.run_context import (
    ARTIFACT_BY_FILENAME,
    BASE_DIR,
    RunContext,
    atomic_write_json,
    importance_unresolved,
    resolve_published_run,
    validate_run_id,
)
from run_logging import progress_stage, run_with_file_logging


def _replace_embedded_run_ids(value, run_id):
    if isinstance(value, dict):
        return {
            key: run_id if key == "run_id" else _replace_embedded_run_ids(item, run_id)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_replace_embedded_run_ids(item, run_id) for item in value]
    return value


def _validate_checkpoint_source(ctx, source_run_id, *, allow_unpublished=False):
    if not source_run_id:
        raise ValueError("A published source run is required for checkpoint execution")
    published = resolve_published_run(ctx.runs_dir)
    if published is not None and published[0] == source_run_id:
        _, source_dir, manifest = published
    elif allow_unpublished:
        source_run_id = validate_run_id(source_run_id)
        source_dir = ctx.runs_dir / source_run_id
        if source_dir.is_symlink() or not source_dir.is_dir():
            raise ValueError("Relationship checkpoint source run is unavailable")
        manifest_path = source_dir / "manifest.json"
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise ValueError("Relationship checkpoint source must have a valid manifest")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    else:
        raise ValueError("Checkpoint source must be the latest published run")
    summary = validate_run_artifacts(
        source_dir,
        source_run_id,
        check_manifest=True,
        require_analysis=True,
    )
    if importance_unresolved(summary):
        raise ValueError("Unresolved importance review. Restart from filtering.")
    return source_dir, manifest


def _seed_checkpoint(ctx, source_dir, manifest):
    """Copy manifested JSON artifacts and bind them to this new run."""
    copied = set()
    root = source_dir.resolve(strict=True)
    for entry in manifest.get("files", []):
        filename = entry.get("filename")
        if (
            filename not in ARTIFACT_BY_FILENAME
            or filename in copied
        ):
            raise ValueError("Checkpoint manifest contains an unknown or duplicate artifact")
        source = root / filename
        if source.is_symlink() or source.resolve(strict=True).parent != root:
            raise ValueError(f"Unsafe checkpoint artifact: {filename}")
        payload = json.loads(source.read_text(encoding="utf-8"))
        ctx.write_json(filename, _replace_embedded_run_ids(payload, ctx.run_id))
        copied.add(filename)

    required = {
        "news.json",
        "semantic_filtered_news.json",
        "review_news.json",
        "dropped_news.json",
        "review_decisions.json",
        "clustered_events.json",
        "event_relationships.json",
        "entity_enriched_events.json",
        "cluster_pair_audit.json",
    }
    if not required.issubset(copied):
        raise ValueError("Checkpoint source is missing required pipeline artifacts")


def _checkpoint_candidates(ctx):
    from preprocessing.review_triage import article_review_key

    passed = ctx.read_json("semantic_filtered_news.json")
    review = ctx.read_json("review_news.json")
    decisions = ctx.read_json("review_decisions.json").get("decisions", [])
    decisions_by_id = {
        str(row.get("article_id") or ""): row
        for row in decisions
        if isinstance(row, dict)
    }
    candidates = list(passed)
    for article in review:
        decision = decisions_by_id.get(article_review_key(article), {})
        if decision.get("decision") != "approved":
            continue
        candidates.append({
            **article,
            "review_decision": "approved",
            "review_decision_source": decision.get("decision_source"),
            "review_decision_reason": decision.get("decision_reason"),
        })
    return candidates


def _run_final_analysis(events, ctx, *, use_grok, start_from="collection", location_status=None):
    """Run GPU-owning analysis stages sequentially before publishing outputs."""
    from analysis.entity_extractor import save_entities
    from analysis.location_resolution import run as resolve_locations
    from analysis.map_localization import generate_map_display_events
    from analysis.stock_extractor import run_stage as extract_stocks
    from analysis.yfinance_prices import run_stage as extract_stock_prices

    progress = AnalysisProgress(ctx, start_from)

    def stock_branch(stock_events):
        progress.run("stock_extraction", extract_stocks, stock_events, ctx)
        progress.run("prices", extract_stock_prices, ctx)

    if start_from in {"stock_extraction", "map_localization"}:
        if start_from == "stock_extraction":
            stock_branch(events)
        progress.run("map_localization", generate_map_display_events, events, ctx)
        return location_status

    # GLiNER and local Qwen share the single RunPod GPU. Complete and release the
    # location model before the stock stage can wake the local generation server.
    location_status = progress.run(
        "location",
        resolve_locations,
        events,
        audit_path=ctx.artifact_path("location_extraction_audit.json"),
        cache=ctx.cache_dir / "geocoding.sqlite3",
        run_id=ctx.run_id,
        use_grok=use_grok,
    )
    save_entities(events, ctx.artifact_path("entity_enriched_events.json"))

    stock_events = deepcopy(events)
    for event in stock_events:
        event.pop("primary_location", None)
    stock_branch(stock_events)
    progress.run("map_localization", generate_map_display_events, events, ctx)
    return location_status


def _run_checkpoint_pipeline(ctx, start_from, source_run_id, use_grok):
    with progress_stage("checkpoint", start_from=start_from):
        source_dir, manifest = _validate_checkpoint_source(
            ctx,
            source_run_id,
            allow_unpublished=start_from == "relationship_verification",
        )
        ctx.prepare(require_new=start_from == "relationship_verification")
        _seed_checkpoint(ctx, source_dir, manifest)
    ctx.start_from = start_from
    ctx.source_run_id = source_run_id
    print(f"[CHECKPOINT] start_from={start_from} source_run_id={source_run_id}", flush=True)

    if start_from == "clustering":
        enriched_events = _cluster_and_enrich(_checkpoint_candidates(ctx), ctx)
    else:
        enriched_events = ctx.read_json("entity_enriched_events.json")

    if start_from == "relationship_verification":
        if not os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL", "").strip():
            raise ValueError("relationship_verification requires GEOPULSE_LOCAL_LLM_BASE_URL")
        enriched_events = _run_relationship_checkpoint(ctx, enriched_events)
        return _publish_run(ctx, manifest["summary"].get("location_status", "success"))

    location_status = None
    if start_from in {"stock_extraction", "map_localization"}:
        source_summary = manifest.get("summary", {})
        if not isinstance(source_summary, dict):
            source_summary = {}
        location_status = source_summary.get("location_status")
        if location_status not in {"success", "partial_failure", "failed"}:
            location_status = {
                "completed_with_warnings": "partial_failure",
                "partial_failure": "failed",
            }.get(source_summary.get("status"), "success")

    location_status = _run_final_analysis(
        enriched_events, ctx, use_grok=use_grok, start_from=start_from,
        location_status=location_status,
    )
    return _publish_run(ctx, location_status)


def _checkpoint_cluster_state(events, cluster_audit):
    """Rebuild reconciliation bookkeeping from saved artifacts without clustering."""
    import numpy as np
    from preprocessing import event_cluster as ec

    articles = []
    article_to_event = {}
    seen_article_ids = set()
    dates = []
    for event in events:
        for article in event.get("articles", []):
            index = len(articles)
            articles.append(article)
            article_id = str(
                article.get("uuid")
                or article.get("original_url")
                or ec.article_hash(article)
            )
            if article_id in seen_article_ids:
                raise ValueError("Duplicate article in saved clustered events")
            seen_article_ids.add(article_id)
            article_to_event[index] = {
                "event_id": event["event_id"],
                "article_id": article_id,
            }
            dates.append(ec.parse_date(article.get("published_at")))

    article_indices = {
        row["article_id"]: i for i, row in article_to_event.items()
    }
    decisions = {}
    for comparison in cluster_audit.get("comparisons", []):
        a = article_indices.get(comparison.get("article_a_id"))
        b = article_indices.get(comparison.get("article_b_id"))
        if a is not None and b is not None and a != b:
            decisions[(a, b)] = comparison

    # Reconciliation only uses these arrays if it applies a merge. Zero feature
    # values avoid loading or recomputing any embedding model; unknown cohesion
    # is kept unknown by the merge helper below.
    count = len(articles)
    return ec.ClusterState(
        articles=articles,
        embeddings=np.zeros((count, 1), dtype=np.float32),
        similarities=np.zeros((count, count), dtype=np.float32),
        dates=dates,
        decisions=decisions,
        article_to_event={i: row["event_id"] for i, row in article_to_event.items()},
        max_hours=ec.MAX_TIME_GAP_HOURS,
        features_available=False,
    )


def _run_relationship_checkpoint(ctx, enriched_events):
    """Retry missing event-link decisions and reconcile saved clusters only."""
    from analysis.cluster_reconciliation import reconcile
    from analysis.event_relationship_verifier import CallBudget, verify

    cluster_audit = ctx.read_report("cluster_pair_audit.json")
    prior_audit = ctx.read_report("event_relationship_verification_audit.json")
    prior_reconciliation = ctx.read_report("cluster_reconciliation_audit.json")
    prior_comparisons = prior_audit.get("comparisons", [])
    candidates = [row["before"] for row in prior_comparisons]
    unchanged = {
        (row["before"]["event_a_id"], row["before"]["event_b_id"]): row
        for row in prior_comparisons
        if row.get("after") is not None and row.get("status") in ("verified", "cached")
    }
    if not candidates:
        candidates = ctx.read_report("event_relationships.json").get("relationships", [])

    budget = CallBudget.after_clustering(cluster_audit["statistics"])
    progress = AnalysisProgress(ctx, "relationship_verification")
    progress.run(
        "relationship_verification",
        verify,
        enriched_events,
        ctx,
        candidates=candidates,
        unchanged=unchanged,
        budget=budget,
    )
    verification_stats = ctx.read_report("event_relationship_verification_audit.json").get(
        "statistics", {}
    )
    if verification_stats.get("failed") or verification_stats.get("disabled"):
        raise RuntimeError("Event relationship verification did not complete")

    state = _checkpoint_cluster_state(enriched_events, cluster_audit)
    enriched_events = progress.run(
        "reconciliation",
        reconcile,
        enriched_events,
        state,
        ctx,
        budget=budget,
        cluster_audit=cluster_audit,
    )
    reconciliation_stats = ctx.read_report("cluster_reconciliation_audit.json").get(
        "statistics", {}
    )
    if reconciliation_stats.get("failed") or reconciliation_stats.get("pending"):
        raise RuntimeError("Event relationship reconciliation did not complete")
    from analysis.causal_reasoning import analyze
    with progress_stage("causal_reasoning", events=len(enriched_events)):
        analyze(ctx, enriched_events, budget, previous=prior_audit)
    reconciliation_report = ctx.read_report("cluster_reconciliation_audit.json")
    reconciliation_report["previous_reconciliation"] = prior_reconciliation
    ctx.write_json("cluster_reconciliation_audit.json", reconciliation_report)
    mapping = ctx.read_report("cluster_reconciliation_audit.json").get("event_id_map", {})
    _rebind_preserved_event_artifacts(ctx, mapping, enriched_events)
    ctx.write_json("entity_enriched_events.json", enriched_events)
    clustered = [
        {key: value for key, value in event.items() if key not in ("entities", "map_locations")}
        for event in enriched_events
    ]
    ctx.write_json("clustered_events.json", clustered)
    return enriched_events


def _rebind_preserved_event_artifacts(ctx, mapping, events):
    """Carry preserved downstream records forward if reconciliation merged events."""
    if not mapping or all(source == target for source, target in mapping.items()):
        return

    def remap(value):
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                if key in {"event_id", "event_a_id", "event_b_id"} and isinstance(item, str):
                    result[key] = mapping.get(item, item)
                elif key in {"event_ids", "related_event_ids"} and isinstance(item, list):
                    result[key] = list(dict.fromkeys(mapping.get(eid, eid) for eid in item))
                else:
                    result[key] = remap(item)
            return result
        if isinstance(value, list):
            return [remap(item) for item in value]
        return value

    for filename in ("location_extraction_audit.json", "stock_price_history.json"):
        path = ctx.artifact_path(filename)
        if path.is_file():
            ctx.write_json(filename, remap(ctx.read_json(filename)))

    old_data = ctx.read_json("event_stock_relations.json")
    old_audit = ctx.read_report("stock_extraction_audit.json")
    old_audit["calls"] = remap(old_audit.get("calls", []))
    data_by_event = {}
    audit_by_event = {}
    for result in old_data:
        target = mapping.get(result["event_id"], result["event_id"])
        target_result = data_by_event.setdefault(
            target, {"run_id": ctx.run_id, "event_id": target, "related_stocks": []}
        )
        seen = {(row["exchange"], row["ticker"]) for row in target_result["related_stocks"]}
        for stock in result["related_stocks"]:
            key = (stock["exchange"], stock["ticker"])
            if key not in seen:
                target_result["related_stocks"].append(stock)
                seen.add(key)
    for record in old_audit["events"]:
        target = mapping.get(record["event_id"], record["event_id"])
        merged = audit_by_event.get(target)
        if merged is None:
            merged = {**record, "event_id": target, "call_ids": [], "failures": [],
                      "sources": [], "candidates": [], "excluded": []}
            audit_by_event[target] = merged
        merged["call_ids"] = list(dict.fromkeys(merged["call_ids"] + record.get("call_ids", [])))
        merged["failures"].extend(record.get("failures", []))
        merged["sources"] = sorted(set(merged["sources"]) | set(record.get("sources", [])))
        merged["candidates"].extend(record.get("candidates", []))
        merged["excluded"].extend(record.get("excluded", []))
        if record.get("status") == "analyzed":
            merged["status"] = "analyzed"
        elif record.get("status") == "cached" and merged.get("status") != "analyzed":
            merged["status"] = "cached"

    final_data = []
    final_audit_events = []
    for event in events:
        event_id = event["event_id"]
        result = data_by_event.get(
            event_id, {"run_id": ctx.run_id, "event_id": event_id, "related_stocks": []}
        )
        record = audit_by_event[event_id]
        record["extracted"] = result["related_stocks"]
        if not result["related_stocks"]:
            record.pop("minimum_exception", None)
        final_data.append(result)
        final_audit_events.append(record)

    audit_stats = old_audit["statistics"]
    unique_stocks = {
        (stock["exchange"], stock["ticker"])
        for result in final_data for stock in result["related_stocks"]
    }
    analyzed = sum(row["status"] in ("cached", "analyzed") for row in final_audit_events)
    found = sum(bool(row["related_stocks"]) for row in final_data)
    audit_stats.update(
        input_events=len(events),
        analyzed_events=analyzed,
        events_with_stocks=found,
        events_without_stocks=analyzed - found,
        failed_events=sum(row["status"] == "failed" for row in final_audit_events),
        extracted_stock_relations=sum(len(row["related_stocks"]) for row in final_data),
        unique_stocks=len(unique_stocks),
        verified_stocks=sum(stock["verification_status"] == "VERIFIED" for result in final_data for stock in result["related_stocks"]),
        unverified_stocks=sum(stock["verification_status"] != "VERIFIED" for result in final_data for stock in result["related_stocks"]),
        cache_hits=sum(row["status"] == "cached" for row in final_audit_events),
    )
    old_audit["events"] = final_audit_events
    ctx.write_json("event_stock_relations.json", final_data)
    ctx.write_json("stock_extraction_audit.json", old_audit)

    map_path = ctx.artifact_path("map_display_events.json")
    if map_path.is_file():
        payload = remap(ctx.read_json("map_display_events.json"))
        rows = payload.get("events", [])
        by_event = {}
        for row in rows:
            by_event.setdefault(row.get("event_id"), row)
        payload["events"] = list(by_event.values())
        frontend = payload.get("frontend_compatibility")
        if isinstance(frontend, dict) and isinstance(frontend.get("events"), list):
            frontend_by_id = {}
            for row in frontend["events"]:
                event_id = mapping.get(row.get("id"), row.get("id"))
                row["id"] = event_id
                frontend_by_id.setdefault(event_id, row)
            frontend["events"] = list(frontend_by_id.values())
            frontend["causalRelationships"] = [
                row for row in remap(frontend.get("causalRelationships", []))
                if row.get("event_a_id") != row.get("event_b_id")
            ]
        stats = payload.get("statistics", {})
        status_counts = {
            status: sum(row.get("status") == status for row in payload["events"])
            for status in ("generated", "cached", "failed", "disabled", "skipped_call_limit")
        }
        stats.update(
            input_events=len(events),
            map_eligible_events=len(events) - status_counts["disabled"],
            generated=status_counts["generated"],
            cache_hits=status_counts["cached"],
            failed=status_counts["failed"],
            disabled=status_counts["disabled"],
            skipped_call_limit=status_counts["skipped_call_limit"],
        )
        ctx.write_json("map_display_events.json", payload)


def _main_impl(
    selected_feed_ids=None,
    use_grok=True,
    run_id=None,
    data_dir=None,
    *,
    start_from="collection",
    source_run_id=None,
    importance_mode="embedding",
):
    # Load settings before importing collectors or freezing embedding identities.
    load_dotenv(BASE_DIR / ".env")
    if start_from not in {
        "collection", "filtering", "clustering", "relationship_verification",
        "location", "stock_extraction", "map_localization",
    }:
        raise ValueError(f"Unsupported pipeline checkpoint: {start_from}")
    if importance_mode not in {"embedding", "direct_llm"}:
        raise ValueError(f"Unsupported news importance mode: {importance_mode}")
    configured_run_id = run_id or os.getenv("GEOPULSE_RUN_ID") or None
    ctx = RunContext(run_id=configured_run_id, data_dir=data_dir)
    ctx.importance_mode = importance_mode
    print(f"[RUN] id={ctx.run_id}", flush=True)
    print(f"[RUN] output_dir={ctx.run_dir}", flush=True)
    if start_from not in {"collection", "filtering"}:
        return _run_checkpoint_pipeline(ctx, start_from, source_run_id, use_grok)

    with progress_stage("collection" if start_from == "collection" else "reuse_collection"):
        from collectors.news import fetch_news, save_news

        if start_from == "filtering":
            if not source_run_id or source_run_id == ctx.run_id or selected_feed_ids:
                raise ValueError("Filtering requires a separate source run and no feed selection")
            articles = load_collected_news(ctx.runs_dir, source_run_id)
            ctx.prepare(require_new=True)
            ctx.start_from = start_from
            ctx.source_run_id = source_run_id
            print(f"[CHECKPOINT] start_from=filtering source_run_id={source_run_id}", flush=True)
            articles = _replace_embedded_run_ids(articles, ctx.run_id)
        else:
            if source_run_id is not None:
                raise ValueError("source_run_id is only valid for checkpoint execution")
            ctx.prepare()
            print("\n===== NEWS COLLECTION =====")
            articles = fetch_news(selected_feed_ids=selected_feed_ids, use_grok=use_grok)
            if not articles:
                raise RuntimeError("선택한 RSS 피드에서 뉴스를 수집하지 못했습니다")
        print(f"[COLLECTED] {len(articles)}개", flush=True)
        save_news(articles, "news.json", output_dir=ctx.run_dir)

    candidates = _filter_articles(articles, ctx, importance_mode=importance_mode)
    enriched_events = _cluster_and_enrich(candidates, ctx)
    location_status = _run_final_analysis(enriched_events, ctx, use_grok=use_grok)
    total_entities = sum(len(event.get("entities", [])) for event in enriched_events)
    events_with_entities = sum(bool(event.get("entities")) for event in enriched_events)
    print(f"[NER] Extracted: {total_entities} event-entity records")
    print(f"[NER] Events with entities: {events_with_entities}/{len(enriched_events)}")
    print(f"[NER] Saved: {ctx.artifact_path('entity_enriched_events.json')}")
    return _publish_run(ctx, location_status)


def _filter_articles(articles, ctx, *, importance_mode="embedding"):
    with progress_stage("filter_initialization"):
        from preprocessing import qwen_embedding
        from preprocessing.review_triage import select_approved_review_articles
        from collectors.news import save_news

    if importance_mode == "direct_llm":
        from analysis.news_importance_verifier import classify_articles
        from preprocessing import local_model_runtime

        print("\n===== DIRECT LLM IMPORTANCE CLASSIFICATION =====")
        with progress_stage("importance_classification", articles=len(articles)) as set_outcome:
            results, importance_audit = classify_articles(
                articles,
                run_id=ctx.run_id,
                importance_mode="direct_llm",
                stage="news_importance_classification",
            )
            importance_audit["importance_mode"] = "direct_llm"
            set_outcome(importance_audit["status"])
            ctx.write_json("news_importance_audit.json", importance_audit)

        warm = results["passed"] + results["review"]
        local_model_runtime.sleep_local_inference_server()
        try:
            with progress_stage("event_embeddings", articles=len(warm)):
                qwen_embedding.precompute_event_embeddings(warm)
        finally:
            qwen_embedding.release_model()
    else:
        from preprocessing import semantic_filter
        from analysis.news_importance_verifier import verify_uncertain

        print("\n===== SEMANTIC FILTERING =====")
        try:
            with progress_stage("semantic_filter", articles=len(articles)):
                results = semantic_filter.analyze_news(articles, show_all=False)
            warm = results["passed"] + results["review"]
            with progress_stage("event_embeddings", articles=len(warm)):
                qwen_embedding.precompute_event_embeddings(warm)
        finally:
            semantic_filter.load_engine.cache_clear()
            qwen_embedding.release_model()

        with progress_stage("importance_verification", review=len(results["review"])) as set_outcome:
            results, importance_audit = verify_uncertain(results, run_id=ctx.run_id)
            set_outcome(importance_audit["status"])
            importance_audit["importance_mode"] = "embedding"
            ctx.write_json("news_importance_audit.json", importance_audit)

    filenames = {
        "passed": "semantic_filtered_news.json",
        "review": "review_news.json",
        "dropped": "dropped_news.json",
    }

    for status, filename in filenames.items():
        save_news(results[status], filename, output_dir=ctx.run_dir)

    for status in ["passed", "review", "dropped"]:

        print(f"\n===== {status.upper()} =====")

        for article in results[status]:
            if "relevance_prob" in article:
                details = (
                    f"[{article['relevance_prob']:.2f}] "
                    f"[{article['semantic_margin']:+.3f}] "
                    f"[{article['category']}] "
                )
            else:
                details = (
                    f"[{article.get('importance_validation', {}).get('verdict', status.upper())}] "
                )
            print(
                f"{details}{article.get('title', '')}"
                + (f"  ({article.get('reason', '')})" if status == "dropped" else "")
            )

    print("\n===== REVIEW SELECTION =====")
    with progress_stage("review_selection", review=len(results["review"])):
        approved, report = select_approved_review_articles(
            results["review"], approvals_path=ctx.data_dir / "review_approvals.json", run_id=ctx.run_id
        )
        save_news(report, "review_decisions.json", output_dir=ctx.run_dir)
        counts = report["counts"]
        candidates = results["passed"] + approved
        summary = {
            "articles": len(articles), "passed": len(results["passed"]),
            "review": len(results["review"]), "dropped": len(results["dropped"]),
            "approved_review": len(approved), "rejected_review": counts["rejected"],
            "pending_review": counts["pending_review"], "clustering_input": len(candidates),
        }
        print(f"[REVIEW] {json.dumps(summary)}", flush=True)
        unresolved = importance_unresolved(summary)
        importance_audit["selection"] = {
            **summary, "status": "failed" if unresolved else "completed",
            "failure_reason": "all_review_without_approval" if unresolved else None,
        }
        ctx.write_json("news_importance_audit.json", importance_audit)
        if unresolved:
            reason = (
                f"All {len(articles)} articles in REVIEW with no approval "
                f"(verifier={importance_audit['status']}, pending={counts['pending_review']})"
            )
            print(f"[PUBLISH ABORTED] {reason}", flush=True)
            raise RuntimeError(reason)
    return candidates


def _cluster_and_enrich(candidates, ctx):
    with progress_stage("analysis_initialization"):
        from collectors.news import fetch_public_article_bodies, save_news
        from preprocessing.event_cluster import cluster_events, print_events
        from analysis.cluster_reconciliation import reconcile
        from analysis.entity_extractor import extract_entities
        from analysis.event_relationship_verifier import CallBudget, synchronize, verify

    print("\n===== PUBLIC ARTICLE BODY ENRICHMENT =====")
    with progress_stage("article_bodies", articles=len(candidates)):
        fetch_public_article_bodies(candidates)

    print("\n===== EVENT CLUSTERING =====")
    with progress_stage("clustering", articles=len(candidates)):
        events, cluster_state = cluster_events(
            candidates,
            similarity_threshold=0.65,
            max_time_gap_hours=72,
            output_dir=ctx.run_dir,
            run_id=ctx.run_id,
            return_state=True,
            cache_path=ctx.cache_dir / "event_cluster.sqlite3",
        )
        synchronize(events, [])
        save_news(events, "clustered_events.json", output_dir=ctx.run_dir)
        print_events(events)

    print("\n===== CLUSTER SUMMARY =====")
    print(f"[INPUT] {len(candidates)}개")
    print(f"[EVENTS] {len(events)}개")
    print(f"[MERGED] {len(candidates) - len(events)}개")
    if candidates:
        print(f"[REDUCTION] {(1 - len(events) / len(candidates)) * 100:.1f}%")

    print("\n===== ENTITY EXTRACTION =====")
    with progress_stage("entity_extraction", events=len(events)):
        enriched_events = extract_entities(events)
    with progress_stage("relationship_verification", events=len(events)):
        cluster_audit = ctx.read_report("cluster_pair_audit.json")
        budget = CallBudget.after_clustering(cluster_audit["statistics"])
        verify(enriched_events, ctx, budget=budget)
    with progress_stage("reconciliation", events=len(events)):
        enriched_events = reconcile(
            enriched_events, cluster_state, ctx, budget=budget, cluster_audit=cluster_audit
        )
        if os.getenv("GEOPULSE_LOCAL_LLM_BASE_URL", "").strip() and os.getenv(
            "GEOPULSE_VERIFY_EVENT_RELATIONSHIPS", "1"
        ).strip().lower() not in {"0", "false", "no", "off"}:
            from analysis.causal_reasoning import analyze
            with progress_stage("causal_reasoning", events=len(enriched_events)):
                analyze(ctx, enriched_events, budget)
        events = [
            {k: v for k, v in event.items() if k not in ("entities", "map_locations")}
            for event in enriched_events
        ]
        save_news(events, "clustered_events.json", output_dir=ctx.run_dir)
        print(f"[FINAL EVENTS] {len(events)}개")
    return enriched_events


def main(
    selected_feed_ids=None,
    use_grok=True,
    run_id=None,
    data_dir=None,
    *,
    start_from="collection",
    source_run_id=None,
    importance_mode="embedding",
):
    try:
        return _main_impl(
            selected_feed_ids=selected_feed_ids,
            use_grok=use_grok,
            run_id=run_id,
            data_dir=data_dir,
            start_from=start_from,
            source_run_id=source_run_id,
            importance_mode=importance_mode,
        )
    finally:
        from preprocessing import local_model_runtime
        try:
            local_model_runtime.sleep_local_inference_server()
        except Exception as exc:
            print(
                "[WARNING] Local inference server could not release GPU memory: "
                + type(exc).__name__
            )


def publish_reviewed_run(run_id, *, data_dir=None):
    """Publish only a reviewed checkpoint with its original verified file hashes."""
    ctx = RunContext(run_id=run_id, data_dir=data_dir)
    if ctx.run_dir.is_symlink() or not ctx.run_dir.is_dir():
        raise ValueError("Invalid review directory")
    manifest = ctx.read_report("manifest.json")
    summary = manifest["summary"]
    if (summary.get("status") != "review_required"
            or summary.get("start_from") != "relationship_verification"
            or summary.get("location_status") not in {"success", "partial_failure"}):
        raise ValueError("Expected a relationship checkpoint awaiting review")
    checked = validate_run_artifacts(ctx.run_dir, ctx.run_id, check_manifest=True, require_analysis=True)
    if any(summary.get(key) != value for key, value in checked.items()):
        raise ArtifactIntegrityError(["Reviewed manifest summary mismatch"])
    graph = ctx.read_report("event_relationship_verification_audit.json")["causal_graph"]
    if graph["luna_mode"] != "all" or any(not edge["luna"] for edge in graph["edges"]):
        raise ValueError("Manual publication requires Luna verification of every pair")
    summary["status"] = "success" if summary["location_status"] == "success" else "completed_with_warnings"
    ctx.publish(manifest)
    ctx.run_status = summary["status"]
    print(f"[PUBLISHED] {ctx.latest_pointer_path} -> {ctx.run_id}")
    return ctx


def _publish_run(ctx, location_status):
    """Only a verified, published run can finish with warnings."""
    # 11. 교차 산출물 무결성 및 SHA-256 검사
    print("\n===== INTEGRITY VALIDATION =====")
    try:
        with progress_stage("integrity", run_id=ctx.run_id):
            summary = validate_run_artifacts(ctx.run_dir, ctx.run_id, require_analysis=True)
            if importance_unresolved(summary):
                raise ArtifactIntegrityError(["All articles in REVIEW with no approval"])
            if location_status == "failed":
                ctx.run_status = "partial_failure"
                print(f"[PUBLISH ABORTED] Run {ctx.run_id} failed location analysis", flush=True)
                return ctx
            if location_status in ("success", "partial_failure"):
                status = "success" if location_status == "success" else "completed_with_warnings"
                summary.update(status=status, location_status=location_status)
            if getattr(ctx, "start_from", "collection") != "collection":
                summary.update(start_from=ctx.start_from, source_run_id=ctx.source_run_id)
            if getattr(ctx, "start_from", "collection") in {"collection", "filtering"}:
                summary["importance_mode"] = getattr(
                    ctx, "importance_mode", "embedding"
                )
            if getattr(ctx, "start_from", None) == "relationship_verification":
                summary["status"] = "review_required"
            manifest = build_run_manifest(ctx.run_dir, ctx.run_id, summary=summary)
            verify_manifest_against_disk(ctx.run_dir, manifest)
    except ArtifactIntegrityError as error:
        for detail in error.errors:
            print(f"[INTEGRITY ERROR] {detail}")
        print(
            f"[PUBLISH ABORTED] Run {ctx.run_id} failed integrity validation; "
            "previous latest pointer was preserved."
        )
        raise

    if summary.get("status") == "review_required":
        atomic_write_json(ctx.run_dir / "manifest.json", manifest)
        ctx.run_status = "review_required"
        print(f"[REVIEW REQUIRED] {ctx.run_dir}")
        return ctx

    # 12. 원자적 배포
    print("\n===== ATOMIC PUBLICATION =====")
    with progress_stage("publication", run_id=ctx.run_id):
        pointer = ctx.publish(manifest)
    ctx.run_status = summary.get("status", "success")
    print(f"[INTEGRITY OK] run_id={ctx.run_id} events={summary['events']} articles={summary['articles']}")
    print(f"[PUBLISHED] {ctx.latest_pointer_path} -> {pointer['run_id']}")
    return ctx


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the GeoPulse news pipeline.")
    parser.add_argument(
        "--feed-id",
        action="append",
        dest="selected_feed_ids",
        help="RSS feed ID in publisher:category form; repeat to select multiple feeds.",
    )
    parser.add_argument(
        "--no-grok",
        action="store_false",
        dest="use_grok",
        default=True,
        help="Disable Grok API calls for news and location inference; OpenAI stock analysis remains separate.",
    )
    parser.add_argument(
        "--run-id",
        dest="run_id",
        default=None,
        help="Optional explicit run ID for the execution-scoped output directory.",
    )
    parser.add_argument(
        "--start-from",
        choices=(
            "collection",
            "filtering",
            "clustering",
            "relationship_verification",
            "location",
            "stock_extraction",
            "map_localization",
        ),
        default="collection",
        help=(
            "Start at collection, filtering saved news, event clustering, event relationship "
            "verification/reconciliation, location extraction, stock extraction, or map title/description generation."
        ),
    )
    parser.add_argument(
        "--source-run-id",
        default=None,
        help="Source run for filtering saved news. Other checkpoints require the latest published run.",
    )
    parser.add_argument(
        "--importance-mode",
        choices=("embedding", "direct_llm"),
        default="embedding",
        help="News importance classifier: semantic embeddings or direct local Qwen3.5-27B classification.",
    )
    parser.add_argument("--publish-run-id", help="Publish a reviewed relationship checkpoint without inference.")
    arguments = parser.parse_args()
    if arguments.publish_run_id is not None:
        if (not arguments.publish_run_id or arguments.run_id or arguments.source_run_id
                or arguments.start_from != "collection" or arguments.selected_feed_ids):
            parser.error("--publish-run-id must be used alone")
        publish_reviewed_run(arguments.publish_run_id)
        raise SystemExit(0)

    raise SystemExit(
        run_with_file_logging(
            lambda: main(
                arguments.selected_feed_ids,
                arguments.use_grok,
                run_id=arguments.run_id,
                start_from=arguments.start_from,
                source_run_id=arguments.source_run_id,
                importance_mode=arguments.importance_mode,
            ),
            run_name="GeoPulse pipeline",
        )
    )
