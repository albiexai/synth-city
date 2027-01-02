"""Phone notifications: what a phone reads before it registers (#3526)."""
import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.services.instance_identity import read_factory_instance_id
from app.services.push_keys import PushKeyError, key_path, load_keys

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/phone-notifications", tags=["Phone notifications"])
_NO_STORE = {"Cache-Control": "no-store"}


@router.get("/key")
async def read_public_key(response: Response, db: AsyncSession = Depends(get_db)):
    """The public half of the key that signs the factory's messages. The first read makes the key."""
    response.headers.update(_NO_STORE)
    factory_id = await read_factory_instance_id(db)
    await db.commit()  # no transaction stays open while this waits for the disk
    try:
        keys = await asyncio.to_thread(load_keys, factory_id)
    except PushKeyError as error:
        logger.warning("%s File: %s", error, key_path(factory_id))
        raise HTTPException(503, detail=str(error), headers=_NO_STORE) from None
    return {"public_key": keys.public_key}
