from typing import Any, Mapping

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from core.schemas.subscription import (
    BenefitsResponse,
    InitiateSubscriptionRequest,
    SubscriptionStatusResponse,
)
from core.security import current_user
from core.services.subscription_service import SubscriptionService
from db.database import get_db

subscriptions_router = APIRouter(prefix="/subscriptions", tags=["Subscriptions"])
subscription_service = SubscriptionService()


@subscriptions_router.get(
    "/benefits", response_model=BenefitsResponse, status_code=status.HTTP_200_OK
)
async def get_benefits():
    return await subscription_service.populate_benefits()


@subscriptions_router.post("/initiate", status_code=status.HTTP_200_OK)
async def initiate_subscription(
    payload: InitiateSubscriptionRequest,
    current_user: Mapping[str, Any] = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    return await subscription_service.initiate_subscription(
        user_id=str(current_user["id"]), plan=payload.plan, db=db
    )


@subscriptions_router.get(
    "/status", response_model=SubscriptionStatusResponse, status_code=status.HTTP_200_OK
)
async def get_subscription_status(
    current_user: Mapping[str, Any] = Depends(current_user),
    db: AsyncSession = Depends(get_db),
):
    return await subscription_service.get_status(user_id=str(current_user["id"]), db=db)


@subscriptions_router.post("/webhook", status_code=status.HTTP_200_OK)
async def stripe_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    return await subscription_service.handle_webhook(
        payload=await request.body(),
        sig_header=request.headers.get("stripe-signature", ""),
        db=db,
    )
