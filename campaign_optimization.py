"""Advisory campaign optimization derived only from first-party operational data."""
from collections import Counter
from datetime import timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from models import Campaign, CampaignBudget, CampaignBudgetAllocation, CampaignPost, Post, PublishingDestination, PublishingGroup
import campaigns


def _campaign(db: Session, owner: str, campaign_id: UUID) -> Campaign:
    item = db.scalar(select(Campaign).where(Campaign.id == str(campaign_id), Campaign.owner_user_id == owner, Campaign.deleted_at.is_(None)))
    if item is None:
        raise HTTPException(404, "Campaign not found.")
    return item


def analyze(db: Session, owner: str, campaign_id: UUID) -> dict:
    campaign = _campaign(db, owner, campaign_id)
    progress = campaigns._progress(db, campaign)
    budget = db.scalar(select(CampaignBudget).where(CampaignBudget.campaign_id == campaign.id, CampaignBudget.owner_user_id == owner))
    budget_summary = campaigns.budget_summary(db, owner, campaign.id) if budget else None
    rows = db.execute(
        select(CampaignPost, Post, PublishingGroup, PublishingDestination)
        .join(Post, and_(Post.id == CampaignPost.post_id, Post.owner_user_id == owner))
        .join(PublishingGroup, and_(PublishingGroup.id == CampaignPost.publishing_group_id, PublishingGroup.owner_user_id == owner))
        .outerjoin(PublishingDestination, and_(PublishingDestination.group_id == PublishingGroup.id, PublishingDestination.owner_user_id == owner))
        .where(CampaignPost.campaign_id == campaign.id, CampaignPost.owner_user_id == owner)
    ).all()
    groups = {str(cp.publishing_group_id): (cp, post, group) for cp, post, group, _ in rows}
    destinations = [destination for _, _, _, destination in rows if destination is not None]
    platforms = Counter(d.platform for d in destinations)
    statuses = Counter(d.status for d in destinations)
    content_types = Counter(post.media_type for _, post, _, _ in rows)
    scheduled_hours = Counter()
    for _, _, group, _ in rows:
        if group.scheduled_at:
            scheduled_hours[group.scheduled_at.astimezone(timezone.utc).hour] += 1

    recommendations = []
    if budget_summary:
        if budget_summary["budget_utilization_percent"] >= 100:
            recommendations.append({"type": "budget", "priority": "high", "evidence": {"utilization_percent": budget_summary["budget_utilization_percent"]}, "suggested_action": "Review manually recorded expenditure against the planned budget before scheduling more content."})
        elif budget_summary["threshold_alert"] == "warning":
            recommendations.append({"type": "budget", "priority": "medium", "evidence": {"utilization_percent": budget_summary["budget_utilization_percent"]}, "suggested_action": "Review remaining planned budget and manually recorded expenditure."})
    if progress["failed_posts"]:
        recommendations.append({"type": "publishing", "priority": "high", "evidence": {"failed_posts": progress["failed_posts"]}, "suggested_action": "Inspect failed destinations and retry only after reviewing the failure reason."})
    if destinations and statuses.get("published", 0) == 0:
        recommendations.append({"type": "publishing", "priority": "medium", "evidence": {"destination_statuses": dict(statuses)}, "suggested_action": "Review pending destination readiness and account connectivity."})
    if content_types:
        recommendations.append({"type": "content_distribution", "priority": "low", "evidence": {"media_types": dict(content_types)}, "suggested_action": "Compare the operational distribution of content types with the campaign plan."})
    recommendations.append({"type": "caption_hashtags", "priority": "low", "evidence": {"caption_count": len(groups)}, "suggested_action": "Use the existing authenticated caption or hashtag generation endpoint to request an advisory alternative; no text was generated automatically."})
    recommendations.append({"type": "best_posting_time", "priority": "informational", "status": "insufficient_data", "evidence": {"scheduled_event_count": sum(scheduled_hours.values()), "engagement_metrics_available": False}, "suggested_action": "Collect verified engagement metrics before recommending a best posting time."})
    return {
        "campaign_id": str(campaign.id), "status": "ready" if groups else "insufficient_data",
        "metrics_scope": "operational_only", "engagement_metrics_available": False, "advertising_metrics_available": False,
        "health": {"campaign_status": campaign.status, **progress},
        "budget": budget_summary,
        "publishing": {"groups": len(groups), "destinations": len(destinations), "statuses": dict(statuses), "platforms": dict(platforms)},
        "schedule": {"scheduled_event_count": sum(scheduled_hours.values()), "utc_hour_distribution": dict(sorted(scheduled_hours.items()))},
        "content_distribution": dict(content_types),
        "platform_comparison": {platform: {"destination_count": platforms[platform], "status_counts": dict(Counter(d.status for d in destinations if d.platform == platform))} for platform in sorted(platforms)},
        "recommendations": recommendations,
    }
