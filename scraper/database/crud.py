from datetime import date, datetime
from typing import AsyncIterator

from geoalchemy2 import Geography, Geometry
from sqlalchemy.future import select
from sqlalchemy.orm import joinedload
from sqlalchemy import case, cast, delete, func, insert, or_, update
from sqlalchemy.dialects.postgresql import NUMRANGE

from shared_models import User, Price, Favourite, Flat, Filter, FlatSale, FlatSalesImport
from scraper.database.postgres import postgres_instance
from scraper.schemas.shared import DealType

# An ad is considered removed after this many complete nightly checks in a row without it
MISSED_CHECKS_TO_REMOVE = 2


async def upsert_flat(flat: Flat, price: int) -> Flat:
    """Insert or update a flat and add its price. Returns the upserted Flat with its prices."""
    async with postgres_instance.SessionLocal() as db:
        async with db.begin():  # Auto rollback on failure
            # Upsert the flat
            merged_flat = await db.merge(flat)
            await db.flush()  # Ensure `merged_flat.flat_id` is available

            # Add the new price
            new_price = Price(flat_id=merged_flat.flat_id,
                              price=price, updated_at=flat.created_at)
            db.add(new_price)

        # Commit after exiting the inner begin block
        await db.commit()

        # Refresh merged_flat to load updated relationships (like `prices`)
        await db.refresh(merged_flat)

        # Optionally eager load prices
        await db.refresh(merged_flat, attribute_names=["prices"])

        return merged_flat


async def mark_flat_seen(flat_id: str, url: str, price: int) -> bool:
    """Record that the flat is advertised (again, if it was marked as removed). Returns True if this flat/price pair is already stored.

    The url is updated too: a reposted flat gets a new one, and the nightly check looks ads up by url.
    """
    async with postgres_instance.SessionLocal() as db:
        await db.execute(
            update(Flat)
            .where(Flat.flat_id == flat_id)
            .values(url=url, last_seen_at=func.now(), missed_checks=0, removed_at=None)
        )
        await db.commit()

        query = select(Price).where(
            Price.flat_id == flat_id,
            Price.price == price
        ).limit(1)
        result = await db.execute(query)
        return result.scalars().first() is not None


async def record_active_ads(source: str, deal_type: str, active_urls: set[str], started_at: datetime) -> tuple[int, int, int]:
    """Apply a complete list of a portal's active ads to the stored flats.

    Returns how many stored flats were found, came back after being removed, and were newly marked as removed.
    """
    urls = list(active_urls)
    same_list = (Flat.source == source, Flat.deal_type == deal_type)

    async with postgres_instance.SessionLocal() as db:
        async with db.begin():
            returned = await db.scalar(
                select(func.count()).select_from(Flat)
                .where(*same_list, Flat.url == func.any(urls), Flat.removed_at.is_not(None)))

            found = await db.execute(
                update(Flat)
                .where(*same_list, Flat.url == func.any(urls))
                .values(last_seen_at=func.now(), missed_checks=0, removed_at=None)
                .execution_options(synchronize_session=False))

            missed = await db.execute(
                update(Flat)
                .where(*same_list,
                       Flat.url != func.all(urls),
                       Flat.removed_at.is_(None),
                       # the hourly scrapers may have found it while the check was running
                       or_(Flat.last_seen_at.is_(None), Flat.last_seen_at < started_at))
                .values(missed_checks=Flat.missed_checks + 1,
                        removed_at=case((Flat.missed_checks + 1 >= MISSED_CHECKS_TO_REMOVE, func.now())))
                .returning(Flat.removed_at)
                .execution_options(synchronize_session=False))
            removed = sum(1 for removed_at in missed.scalars() if removed_at is not None)

        return found.rowcount, returned, removed


async def find_flat_by_id(flat_id: str) -> Flat | None:
    """Get a flat by its id together with its prices."""
    async with postgres_instance.SessionLocal() as db:
        query = (
            select(Flat)
            .options(joinedload(Flat.prices))
            .where(Flat.flat_id == flat_id)
        )
        result = await db.execute(query)
        return result.unique().scalar_one_or_none()


async def find_flat_by_url(url: str) -> Flat | None:
    """Get a flat by its URL with prices eagerly loaded."""
    async with postgres_instance.SessionLocal() as db:
        query = (
            select(Flat)
            .options(joinedload(Flat.prices))
            .where(Flat.url == url)
        )
        result = await db.execute(query)
        return result.unique().scalar_one_or_none()


async def add_favorite(flat_id: str, tg_user_id: int) -> bool:
    """Add a favorite if it does not exist. Returns True if added, False if already exists."""
    async with postgres_instance.SessionLocal() as db:
        query = select(Favourite).where(
            Favourite.flat_id == flat_id, Favourite.tg_user_id == tg_user_id
        )
        result = await db.execute(query)

        if result.scalars().first():
            return False

        new_fav = Favourite(flat_id=flat_id, tg_user_id=tg_user_id)
        db.add(new_fav)
        await db.commit()
        return True


async def remove_favorite(flat_id: str, tg_user_id: str) -> bool:
    """Remove a flat from the user's favorites. Returns True if deleted, False if not found."""
    async with postgres_instance.SessionLocal() as db:
        query = select(Favourite).where(
            Favourite.flat_id == flat_id, Favourite.tg_user_id == tg_user_id
        )
        result = await db.execute(query)
        fav = result.scalars().first()

        if not fav:
            return False

        await db.delete(fav)
        await db.commit()
        return True


async def find_favorite(flat_id: str, tg_user_id: str) -> Favourite | None:
    """Check if a flat is in the user's favorites."""
    async with postgres_instance.SessionLocal() as db:
        query = select(Favourite).where(
            Favourite.flat_id == flat_id, Favourite.tg_user_id == tg_user_id
        )
        result = await db.execute(query)
        return result.scalars().first()


async def get_favourites(tg_user_id: int) -> list[Flat]:
    """Get all favorites for a user."""
    async with postgres_instance.SessionLocal() as db:
        query = (
            select(Flat)
            .join(Favourite, Favourite.flat_id == Flat.flat_id)
            .options(joinedload(Flat.prices))
            .where(Favourite.tg_user_id == tg_user_id)
        )
        result = await db.execute(query)
        return result.unique().scalars().all()


async def get_users() -> list[User]:
    """Get all users."""
    async with postgres_instance.SessionLocal() as db:
        query = select(User)
        result = await db.execute(query)
        return result.scalars().all()


async def get_subscribers(
    city: str,
    district: str,
    deal_type: DealType,
    rooms: int,
    price: int,
    area: int,
    floor: int
) -> list[int]:
    """Fetch telegram user ids for active filters that match the given city, district, deal type, and range conditions."""

    async with postgres_instance.SessionLocal() as db:  # Open async session
        query = select(Filter.tg_user_id).where(
            Filter.city == city,
            Filter.district == district,
            Filter.is_active == True,
            Filter.deal_type == deal_type.value,
            # ✅ Check if `rooms` is inside `room_range`
            Filter.room_range.op("@>")(cast((rooms, rooms), NUMRANGE)),
            # ✅ Check if `price` is inside `price_range`
            Filter.price_range.op("@>")(cast((price, price), NUMRANGE)),
            # ✅ Check if `area` is inside `area_range`
            Filter.area_range.op("@>")(cast((area, area), NUMRANGE)),
            # ✅ Check if `floor` is inside `floor_range`
            Filter.floor_range.op("@>")(cast((floor, floor), NUMRANGE))
        )

        result = await db.execute(query)
        return result.scalars().all()


async def deactivate_user_filters(tg_user_id: int) -> int:
    """Deactivate all active filters of a user. Returns the number of filters deactivated."""
    async with postgres_instance.SessionLocal() as db:
        result = await db.execute(
            update(Filter)
            .where(Filter.tg_user_id == tg_user_id, Filter.is_active == True)
            .values(is_active=False)
        )
        await db.commit()
        return result.rowcount


async def get_sales_version() -> str | None:
    """Get the version of the open data the stored sales came from."""
    async with postgres_instance.SessionLocal() as db:
        return await db.scalar(
            select(FlatSalesImport.source_version).order_by(FlatSalesImport.id.desc()).limit(1))


async def replace_flat_sales(batches: AsyncIterator[list[dict]], version: str) -> int:
    """Replace all stored sales in one transaction, so a failure keeps the old ones. Returns the number of sales."""
    async with postgres_instance.SessionLocal() as db:
        async with db.begin():
            before = await db.scalar(select(func.count()).select_from(FlatSale))
            await db.execute(delete(FlatSale))
            count = 0
            async for batch in batches:
                await db.execute(insert(FlatSale), batch)
                count += len(batch)
            if count == 0 or count < before / 2:
                raise ValueError(f"suspiciously few sales: {count}, stored before: {before}")
            db.add(FlatSalesImport(source_version=version, row_count=count))
        return count


async def get_last_sale_date() -> date | None:
    """Get the date of the newest stored sale, or None if there are none."""
    async with postgres_instance.SessionLocal() as db:
        return await db.scalar(select(func.max(FlatSale.sold_at)))


async def find_street_keys(street: str) -> list[str]:
    """Get streets with sales whose name is the given one or ends with it."""
    async with postgres_instance.SessionLocal() as db:
        result = await db.execute(
            select(FlatSale.street_key).distinct().where(or_(
                FlatSale.street_key == street,
                FlatSale.street_key.endswith(f" {street}", autoescape=True))))
        return result.scalars().all()


async def find_street_buildings(street_key: str) -> dict[str, tuple[tuple[float, float], int | None]]:
    """Get ((longitude, latitude), build year) of the street's buildings with sales, by house number."""
    point = cast(FlatSale.location, Geometry)
    async with postgres_instance.SessionLocal() as db:
        result = await db.execute(
            select(FlatSale.house_key, func.ST_X(point), func.ST_Y(point), FlatSale.build_year)
            .distinct(FlatSale.house_key)
            .where(FlatSale.street_key == street_key)
            .order_by(FlatSale.house_key, FlatSale.sold_at.desc()))
        return {house: ((lon, lat), year) for house, lon, lat, year in result}


async def find_sales_in_building(street_key: str, house_key: str, min_price_per_m2: int) -> list[FlatSale]:
    """Get all sales in one building, newest first."""
    async with postgres_instance.SessionLocal() as db:
        result = await db.execute(
            select(FlatSale)
            .where(FlatSale.street_key == street_key, FlatSale.house_key == house_key,
                   FlatSale.price >= FlatSale.area * min_price_per_m2)
            .order_by(FlatSale.sold_at.desc(), FlatSale.deal_id.desc()))
        return result.scalars().all()


async def get_flat_coordinates(flat_id: str) -> tuple[float, float] | None:
    """Get (longitude, latitude) of an ad. Ads without coordinates are stored as 0, 0."""
    async with postgres_instance.SessionLocal() as db:
        row = (await db.execute(
            select(func.ST_X(Flat.location), func.ST_Y(Flat.location))
            .where(Flat.flat_id == flat_id, Flat.location.is_not(None)))).first()
        return (row[0], row[1]) if row and row[0] and row[1] else None


async def find_sales_near(
    point: tuple[float, float],
    radius: int,
    rooms: int,
    area_range: tuple[float, float],
    build_period: tuple[int, int] | None,
    sold_after: date,
    min_price_per_m2: int,
) -> list[tuple[FlatSale, float]]:
    """Get similar flats sold around a (longitude, latitude) point, with distances in metres."""
    center = cast(func.ST_SetSRID(func.ST_MakePoint(*point), 4326), Geography)
    query = select(FlatSale, func.ST_Distance(FlatSale.location, center)).where(
        FlatSale.rooms == rooms,
        FlatSale.sold_at >= sold_after,
        FlatSale.area.between(*area_range),
        FlatSale.price >= FlatSale.area * min_price_per_m2,
        func.ST_DWithin(FlatSale.location, center, radius))
    if build_period is not None:
        query = query.where(FlatSale.build_year.between(*build_period))

    async with postgres_instance.SessionLocal() as db:
        return [(sale, distance) for sale, distance in await db.execute(query)]
