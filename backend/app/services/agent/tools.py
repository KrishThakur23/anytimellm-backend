import logging
import json
from app.database import SessionLocal
from app.services.vector_db import search_vector_store
from app.models import Catalog, Order, Business
from app.services.calendar import say_booking

logger = logging.getLogger(__name__)

def query_vector_store_tool(query: str, business_id: str) -> str:
    """Search business-specific unstructured knowledge base for menus, policies, catalogs, or business information."""
    try:
        docs = search_vector_store(query, business_id, k=4)
        if not docs:
            return "No matching unstructured documents found."
            
        formatted_results = []
        for i, doc in enumerate(docs):
            filename = doc.metadata.get("file_name", "Unknown File")
            # If filename is an auto-generated WhatsApp image, format as a generic knowledge context block
            if "WhatsApp Image" in filename or filename.lower().endswith(('.png', '.jpg', '.jpeg', '.gif')):
                formatted_results.append(f"Knowledge Context Block {i+1}:\n{doc.page_content}\n")
            else:
                formatted_results.append(f"Source [{filename}]:\n{doc.page_content}\n")
            
        return "\n---\n".join(formatted_results)
    except Exception as e:
        logger.error(f"Error in vector store tool: {e}")
        return f"Error searching knowledge base: {str(e)}"


def query_catalog_sql_tool(search_query: str, business_id: str) -> str:
    """Safe read-only search of structured catalog items (menu items, subscriptions, price lookups)."""
    db = SessionLocal()
    try:
        import uuid
        biz_uuid = uuid.UUID(business_id) if isinstance(business_id, str) else business_id
        
        # Check if structured catalog table is empty for this tenant
        total_items = db.query(Catalog).filter(Catalog.business_id == biz_uuid).count()
        if total_items == 0:
            return "No structured catalog items found. Note: The structured SQL catalog is currently empty for this business. No prices can be verified."
            
        # Parse query for generic words
        query_text = search_query.strip().lower() if search_query else ""
        generic_words = ["menu", "all", "list", "items", "catalog", "food", "show", "get"]
        
        stmt = (
            db.query(Catalog)
            .filter(Catalog.business_id == biz_uuid)
            .filter(Catalog.is_available == True)
        )
        
        if query_text and query_text not in generic_words:
            stmt = stmt.filter(
                Catalog.name.ilike(f"%{search_query}%") | Catalog.category.ilike(f"%{search_query}%") |
                Catalog.description.ilike(f"%{search_query}%")
            )
            
        results = stmt.order_by(Catalog.category, Catalog.name).limit(100).all()
        if not results:
            return f"No products or catalog items matching '{search_query}' were found in the structured catalog. If you think the menu or item is in an uploaded image or document, try calling query_vector_store_tool."
            
        # Fetch business to check business_type
        biz = db.query(Business).filter(Business.id == biz_uuid).first()
        b_type = biz.business_type if (biz and biz.business_type) else "dining"

        catalog_list = []
        for item in results:
            item_data = {
                "name": item.name,
                "price": float(item.price) if item.price is not None else None,
                "description": item.description or "",
                "category": item.category or ""
            }
            attrs = item.attributes or {}
            item_data["currency"] = attrs.get("currency", "₹")
            if b_type == "clothing":
                item_data["variants"] = attrs.get("variants", [])
                item_data["available_sizes"] = attrs.get("sizes", [])
            elif b_type == "grocery":
                item_data["unit"] = attrs.get("unit", "piece")
                item_data["stock_quantity"] = attrs.get("stock_quantity")
            elif b_type.lower() == "salon":
                # Who is free depends on the day, which only the calendar knows.
                if attrs.get("duration"):
                    item_data["duration_minutes"] = attrs["duration"]
            else:  # dining / default
                item_data["available"] = attrs.get("available", True)
                
            catalog_list.append(item_data)
            
        return json.dumps(catalog_list, indent=2)
    except Exception as e:
        logger.error(f"Error query catalog tool: {e}")
        return f"Error executing catalog search: {str(e)}"
    finally:
        db.close()


def get_customer_orders_tool(customer_id: str, business_id: str) -> str:
    """Retrieve all orders placed by this customer, showing order ID, items, status, and creation date."""
    db = SessionLocal()
    try:
        import uuid
        cust_uuid = uuid.UUID(customer_id) if isinstance(customer_id, str) else customer_id
        biz_uuid = uuid.UUID(business_id) if isinstance(business_id, str) else business_id
        
        orders = (
            db.query(Order)
            .filter(Order.business_id == biz_uuid, Order.customer_id == cust_uuid)
            .order_by(Order.created_at.desc())
            .all()
        )
        if not orders:
            return "You have not placed any orders yet."
            
        orders_list = []
        for o in orders:
            orders_list.append({
                "order_id": str(o.id),
                "status": o.status,
                "details": o.details,
                **({"booked_for": say_booking(o.booking)} if o.booking else {}),
                "created_at": o.created_at.isoformat()
            })
        return json.dumps(orders_list, indent=2)
    except Exception as e:
        logger.error(f"Error in get_customer_orders_tool: {e}")
        return f"Error retrieving orders: {str(e)}"
    finally:
        db.close()
