from typing import List
from geoalchemy2 import Geometry
from sqlalchemy import DECIMAL, TIMESTAMP, CheckConstraint, Column, Index, SmallInteger, String, Text, func
from shared_models.base import Base
from sqlalchemy.dialects.postgresql import BYTEA
from sqlalchemy.orm import relationship, Mapped
from shared_models.price import Price
from shared_models.favorite import Favourite


class Flat(Base):
    __tablename__ = "flats"

    flat_id = Column(String(255), primary_key=True)
    source = Column(String(30), nullable=False)
    deal_type = Column(String(30), nullable=False)
    url = Column(Text, nullable=False)
    district = Column(String(100), nullable=False)
    city = Column(String(50), nullable=True)
    street = Column(String(150), nullable=False)
    rooms = Column(SmallInteger, nullable=False)
    floors_total = Column(SmallInteger, nullable=True)
    floor = Column(SmallInteger, nullable=True)
    area = Column(DECIMAL(5, 2), nullable=False)
    series = Column(Text, nullable=False)
    # Geospatial point (longitude, latitude)
    location = Column(Geometry("POINT", srid=4326))
    image_data = Column(BYTEA, default=b"")  # Binary data for images
    created_at = Column(TIMESTAMP(timezone=True),
                        server_default=func.now())
    # last time a scraper found the ad on the portal; NULL if not since we started tracking it
    last_seen_at = Column(TIMESTAMP(timezone=True), nullable=True)

    # complete nightly checks in a row that did not find the ad
    missed_checks = Column(SmallInteger, server_default="0", nullable=False)
    # when we concluded the ad is gone; NULL while it is active
    removed_at = Column(TIMESTAMP(timezone=True), nullable=True)

    # Relationship with prices table
    prices: Mapped[List["Price"]] = relationship("Price", back_populates="flat",
                                                 cascade="all, delete")

    # Relationship with favourites table
    favourites: Mapped[List["Favourite"]] = relationship(
        "Favourite", back_populates="flat", cascade="all, delete")

    __table_args__ = (
        Index("idx_flat_location", location, postgresql_using="GIST"),
        CheckConstraint("rooms > 0", name="rooms_check"),
        CheckConstraint("area > 0", name="area_check"),
        CheckConstraint(
            "(floor IS NULL OR floors_total IS NULL OR floor <= floors_total)",
            name="floor_vs_total_floor_check"
        ),
        CheckConstraint(
            "(floors_total IS NULL OR floors_total > 0)",
            name="floors_total_check"
        ),
        CheckConstraint(
            "(floor IS NULL OR floor > 0)",
            name="floor_check"
        ),
    )

    def __str__(self):
        return (
            f" Flat {self.flat_id}: \n"
            f" - {self.rooms} rooms, {self.area}m²\n"
            f" - {self.price if hasattr(self, 'price') else 'no price'}€, {self.street}, {self.city}\n"
            f" - (Floor {self.floor}/{self.floors_total})\n"
            f" - {self.deal_type} deal\n"
            f" - {self.source} source\n"
            f" - Created at {self.created_at.strftime('%Y-%m-%d %H:%M:%S')}\n"
            f" - URL: {self.url}\n"
            f" - Series: {self.series}\n"
            f" - Location: {self.location}\n"
            f" - Image data size: {len(self.image_data) if self.image_data else 0} bytes"
        )
