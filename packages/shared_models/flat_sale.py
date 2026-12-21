from geoalchemy2 import Geography
from sqlalchemy import DECIMAL, TIMESTAMP, Column, Date, Index, Integer, SmallInteger, String, Text, func
from shared_models.base import Base


class FlatSale(Base):
    """A registered sale of one whole flat, from the State Land Service (VZD) open data."""
    __tablename__ = "flat_sales"

    deal_id = Column(Integer, primary_key=True, autoincrement=False)
    sold_at = Column(Date, nullable=False)
    price = Column(Integer, nullable=False)
    area = Column(DECIMAL(7, 2), nullable=False)
    rooms = Column(SmallInteger, nullable=False)
    floor = Column(SmallInteger, nullable=True)
    floors_total = Column(SmallInteger, nullable=True)
    build_year = Column(SmallInteger, nullable=True)
    # street and house number, without the flat number
    address = Column(String(200), nullable=False)
    # normalized address parts, see scraper/sales/address.py
    street_key = Column(String(150), nullable=False)
    house_key = Column(String(30), nullable=False)
    location = Column(Geography("POINT", srid=4326, spatial_index=False),
                      nullable=False)

    __table_args__ = (
        Index("idx_flat_sales_address", street_key, house_key),
        Index("idx_flat_sales_rooms_sold_at", rooms, sold_at),
    )


class FlatSalesImport(Base):
    """Which version of the open data flat_sales was last filled from."""
    __tablename__ = "flat_sales_imports"

    id = Column(Integer, primary_key=True, autoincrement=True)
    source_version = Column(Text, nullable=False)
    row_count = Column(Integer, nullable=False)
    imported_at = Column(TIMESTAMP(timezone=True),
                         server_default=func.now(), nullable=False)
