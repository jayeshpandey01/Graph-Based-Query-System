from typing import TypedDict, Optional, List
from langgraph.graph import StateGraph, END
from langchain_core.prompts import PromptTemplate
from langchain_ollama import ChatOllama
from neo4j import GraphDatabase
import os
import requests

from dotenv import load_dotenv
load_dotenv()

# State Definition
class GraphState(TypedDict, total=False):
    question: str
    intent: Optional[str]        # 'domain_query', 'unsafe', 'general', 'error'
    cypher_query: Optional[str]
    query_results: Optional[List[dict]]
    table_data: Optional[List[dict]]  # Flattened table rows for UI and LLM grounding
    final_response: Optional[str]
    error: Optional[str]
    retry_count: Optional[int]
    discovered_entities: Optional[List[dict]] # New: List of {id, label} pairs

# Initialize Local Ollama model with retries
llm = ChatOllama(
    model="phi3:mini",
    temperature=0
)

NEO4J_URI = os.getenv("NEO4J_URI", "bolt://localhost:7687")
NEO4J_AUTH = (os.getenv("NEO4J_USER", "neo4j"), os.getenv("NEO4J_PASSWORD", "password"))

SCHEMA_CONTEXT = """
Node Labels & Properties:
- Customer {id, name, category, creationDate, isBlocked}
- SalesOrder {id, creationDate, totalNetAmount, transactionCurrency, overallDeliveryStatus, salesOrderType}
- SalesOrderItem {id, salesOrder, itemNumber, material, requestedQuantity, netAmount, currency, plant, storageLocation}
- SalesOrderScheduleLine {id, salesOrder, salesOrderItem, scheduleLineNumber, confirmedDeliveryDate, confirmedQuantity, unit}
- OutboundDelivery {id, creationDate, overallGoodsMovementStatus, overallPickingStatus, shippingPoint, actualGoodsMovementDate}
- OutboundDeliveryItem {id, deliveryDocument, itemNumber, actualDeliveryQuantity, deliveryQuantityUnit, plant, storageLocation, referenceSdDocument, referenceSdDocumentItem}
- BillingDocument {id, billingDocumentDate, totalNetAmount, transactionCurrency, isCancelled, billingDocumentType}
- BillingDocumentItem {id, billingDocument, material, billingQuantity, netAmount, referenceSdDocument, referenceSdDocumentItem}
- Product {id, type, group, baseUnit, netWeight, creationDate, description}
- AccountingDocument {id, companyCode, fiscalYear, clearingDate, amountInTransactionCurrency, transactionCurrency, postingDate, documentDate}
- Plant {id, name, salesOrganization, profitCenter, mrpType}
- StorageLocation {id, code, plantId}
- Address {id, cityName, streetName, country, postalCode, houseNumber}

Relationships:
- (Customer)-[:PLACED]->(SalesOrder)
- (SalesOrder)-[:HAS_ITEM]->(SalesOrderItem)
- (SalesOrderItem)-[:IS_PRODUCT]->(Product)
- (SalesOrderItem)-[:HAS_SCHEDULE_LINE]->(SalesOrderScheduleLine)
- (SalesOrderItem)-[:SHIPPED_FROM]->(Plant)
- (SalesOrderItem)-[:STORED_IN]->(StorageLocation)
- (OutboundDelivery)-[:HAS_ITEM]->(OutboundDeliveryItem)
- (OutboundDeliveryItem)-[:FULFILLS]->(SalesOrderItem)
- (OutboundDeliveryItem)-[:SHIPPED_FROM]->(Plant)
- (OutboundDeliveryItem)-[:STORED_IN]->(StorageLocation)
- (BillingDocument)-[:BILLED_TO]->(Customer)
- (BillingDocument)-[:HAS_ACCOUNTING_DOC]->(AccountingDocument)
- (BillingDocument)-[:HAS_ITEM]->(BillingDocumentItem)
- (BillingDocumentItem)-[:BILLS_FOR]->(OutboundDeliveryItem)
- (Customer)-[:PAID]->(AccountingDocument)
- (Plant)-[:HAS_ADDRESS]->(Address)
- (Customer)-[:HAS_ADDRESS]->(Address)
- (Plant)-[:HAS_STORAGE_LOCATION]->(StorageLocation)
- (Product)-[:PRODUCED_AT]->(Plant)
- (Product)-[:STORED_IN]->(StorageLocation)

Important Rules:
1. IDs are strings (e.g. '740506').
2. SalesOrder does NOT have a 'status' property. Use 'overallDeliveryStatus' instead.
3. If a user asks for 'orders for customer X', search (Customer {id: 'X'})-[:PLACED]->(o:SalesOrder).
4. Address properties (streetName, cityName, country) are ONLY on the Address node. To find a Plant's address, you MUST join: (p:Plant)-[:HAS_ADDRESS]->(a:Address).
5. Relationships are typed. Use upper case (e.g., :PLACED, :HAS_ITEM).
6. Plants and Customers can have Addresses via :HAS_ADDRESS.
"""

def detect_intent(state: GraphState) -> GraphState:
    question = state["question"].lower()
    
    unsafe_keywords = ["delete", "remove", "drop", "truncate", "alter", "set ", "merge ", "insert "]
    for kw in unsafe_keywords:
        if kw in question:
            return {"intent": "unsafe"}
            
    general_keywords = ["joke", "weather", "hello", "hi", "how are you", "write code", "python", "javascript"]
    if any(question.startswith(kw) for kw in general_keywords):
        return {"intent": "general"}
        
    return {"intent": "domain_query"}


def discover_entities(state: GraphState) -> GraphState:
    import re
    question = state["question"]
    # Simple regex to find potential IDs (numeric or alphanumeric)
    # Looking for chunks that look like IDs (e.g., 740506, 310000108, 5000000021)
    potential_ids = re.findall(r'\b\d{5,12}\b', question)
    
    if not potential_ids:
        return {"discovered_entities": []}
    
    discovered = []
    
    # NLP / Vector Search for better understanding
    def get_embedding(text, model="phi3:mini"):
        try:
            url = os.getenv("OLLAMA_URL", "http://localhost:11434/api/embeddings")
            response = requests.post(url, json={"model": model, "prompt": text}, timeout=5)
            return response.json().get("embedding")
        except:
            return None

    try:
        driver = GraphDatabase.driver(NEO4J_URI, auth=NEO4J_AUTH)
        with driver.session() as session:
            # 1. Exact ID Search (Regex based)
            for pid in potential_ids:
                result = session.run(
                    "MATCH (n) WHERE n.id = $id RETURN labels(n) as labels, n.id as id LIMIT 1",
                    id=pid
                )
                record = result.single()
                if record:
                    discovered.append({"id": record["id"], "labels": record["labels"]})
            
            # 2. Semantic Search (NLP/Vector fallback if no IDs found or for context)
            if not discovered or len(potential_ids) == 0:
                query_vector = get_embedding(question)
                if query_vector:
                    # Search Products
                    product_results = session.run(
                        "CALL db.index.vector.queryNodes('product_description_vector', 3, $query_vector) YIELD node, score RETURN node.id as id, labels(node) as labels",
                        query_vector=query_vector
                    )
                    for res in product_results:
                        discovered.append({"id": res["id"], "labels": res["labels"], "semantic": True})
                    
                    # Search Customers
                    customer_results = session.run(
                        "CALL db.index.vector.queryNodes('customer_name_vector', 2, $query_vector) YIELD node, score RETURN node.id as id, labels(node) as labels",
                        query_vector=query_vector
                    )
                    for res in customer_results:
                        discovered.append({"id": res["id"], "labels": res["labels"], "semantic": True})

        driver.close()
    except Exception as e:
        print(f"Error in entity discovery: {e}")
        
    return {"discovered_entities": discovered}


# ── Deterministic query templates for common patterns ────────────────────
# Avoids LLM entirely for well-known query shapes, preventing hallucination.
QUERY_TEMPLATES = [
    # Summary of an order
    (r"summary.*order\s+(\d+)|order\s+(\d+).*summary",
     lambda m: f"MATCH (o:SalesOrder {{id: '{m.group(1) or m.group(2)}'}}) "
               f"OPTIONAL MATCH (o)-[r1:HAS_ITEM]->(i:SalesOrderItem) "
               f"OPTIONAL MATCH (i)-[r2:IS_PRODUCT]->(p:Product) "
               f"RETURN o, r1, i, r2, p"),
    # Items in order
    (r"items?\s+in\s+order\s+(\d+)|order\s+(\d+).*items?",
     lambda m: f"MATCH (o:SalesOrder {{id: '{m.group(1) or m.group(2)}'}}) "
               f"-[r:HAS_ITEM]->(i:SalesOrderItem) RETURN o, r, i"),
    # Orders for customer
    (r"orders?\s+(for|of|by)\s+(customer\s+)?(\d+)",
     lambda m: f"MATCH (c:Customer {{id: '{m.group(3)}'}}) "
               f"-[r:PLACED]->(o:SalesOrder) RETURN c, r, o"),
    # Delivery status of order
    (r"(delivery\s+status|status).*order\s+(\d+)|order\s+(\d+).*(delivery\s+status|status)",
     lambda m: f"MATCH (o:SalesOrder {{id: '{m.group(2) or m.group(3)}'}}) "
               f"RETURN o, o.overallDeliveryStatus"),
    # Plant address
    (r"address.*plant\s+(\d+)|plant\s+(\d+).*address",
     lambda m: f"MATCH (p:Plant {{id: '{m.group(1) or m.group(2)}'}}) "
               f"-[r:HAS_ADDRESS]->(a:Address) RETURN p, r, a"),
    # Customer address
    (r"address.*customer\s+(\d+)|customer\s+(\d+).*address",
     lambda m: f"MATCH (c:Customer {{id: '{m.group(1) or m.group(2)}'}}) "
               f"-[r:HAS_ADDRESS]->(a:Address) RETURN c, r, a"),
    # Billing / invoice for order
    (r"(billing|invoice).*order\s+(\d+)|order\s+(\d+).*(billing|invoice)",
     lambda m: f"MATCH (o:SalesOrder {{id: '{m.group(2) or m.group(3)}'}}) "
               f"-[r1:HAS_ITEM]->(i:SalesOrderItem)<-[r2:FULFILLS]-(di:OutboundDeliveryItem) "
               f"<-[r3:BILLS_FOR]-(bi:BillingDocumentItem)<-[r4:HAS_ITEM]-(b:BillingDocument) "
               f"RETURN o, r1, i, r2, di, r3, bi, r4, b"),
]

def try_template_match(question: str):
    """Return a ready-made Cypher query if question matches a template, else None."""
    import re
    q = question.lower()
    for pattern, builder in QUERY_TEMPLATES:
        m = re.search(pattern, q)
        if m:
            try:
                return builder(m)
            except Exception:
                continue
    return None


def generate_cypher(state: GraphState) -> GraphState:
    question = state["question"]
    error = state.get("error") # Check if we are in a retry/repair loop
    current_retries = state.get("retry_count", 0)
    
    if current_retries >= 3:
        return {"error": f"Failed to generate valid Cypher after 3 attempts. Last error: {error}"}
    
    repair_context = ""
    if error and state.get("cypher_query"):
        repair_context = f"\n\nPREVIOUS FAILED QUERY: {state['cypher_query']}\nERROR: {error}\nFIX THE QUERY ABOVE. Do NOT use the variable `p` for two different things."

    # ── Fast path: try deterministic template before calling LLM ──────────
    if not repair_context:  # Only skip LLM on first attempt (not during repair)
        template_cypher = try_template_match(question)
        if template_cypher:
            print(f"[Template Match] Using pre-built query: {template_cypher}")
            return {"cypher_query": template_cypher, "error": None, "retry_count": current_retries + 1}

    prompt = PromptTemplate(
        input_variables=["schema", "entities", "question", "repair_context"],
        template=(
            "TASK: Generate ONE simple Neo4j Cypher query to answer the question.\n"
            "STRICT RULES:\n"
            "1. Output ONLY the Cypher query. NO explanation, NO markdown, NO extra text.\n"
            "2. Start with MATCH. End after the first RETURN clause. ONE query only.\n"
            "3. Keep it SIMPLE: at most 3 MATCH clauses. Do NOT use EXISTS, COLLECT, SIZE, or subqueries.\n"
            "4. NEVER use unbounded paths like -[*]-. Do NOT use variable-length paths at all.\n"
            "5. Use exact relationship types from schema (e.g. :PLACED, :HAS_ITEM).\n"
            "6. CRITICAL: Use the Node Labels from 'Entities found'. If '740506' is a SalesOrder, do NOT treat it as Customer.\n"
            "7. Always RETURN the node variables AND any relationships between them (e.g. MATCH (o)-[r]->(i) RETURN o, r, i) so the graph can render the complete path.\n"
            "8. IDs are strings. Use exact IDs if provided (e.g. {{id: '740506'}}).\n"
            "9. If the question is already a Cypher query, ensure you refine it to return both nodes and relationships for visualization.\n\n"
            "Schema:\n{schema}\n\n"
            "Entities found in question: {entities}\n\n"
            "Examples (follow these EXACTLY as templates):\n"
            "Q: Give me a summary of order 740506\n"
            "A: MATCH (o:SalesOrder {{id: '740506'}}) OPTIONAL MATCH (o)-[r:HAS_ITEM]->(i:SalesOrderItem) RETURN o, r, i\n\n"
            "Q: Show orders for customer 310000108\n"
            "A: MATCH (c:Customer {{id: '310000108'}})-[r:PLACED]->(o:SalesOrder) RETURN c, r, o\n\n"
            "Q: What items are in order 740506?\n"
            "A: MATCH (o:SalesOrder {{id: '740506'}})-[r:HAS_ITEM]->(i:SalesOrderItem) RETURN o, r, i\n\n"
            "Q: What is the delivery status of order 740506?\n"
            "A: MATCH (o:SalesOrder {{id: '740506'}}) RETURN o, o.overallDeliveryStatus\n\n"
            "Q: Which plant is order 740506 shipping from?\n"
            "A: MATCH (o:SalesOrder {{id: '740506'}})-[r1:HAS_ITEM]->(oi:SalesOrderItem)-[r2:SHIPPED_FROM]->(p:Plant) RETURN o, r1, oi, r2, p\n\n"
            "Q: What is the city and street for plant 1920?\n"
            "A: MATCH (p:Plant {{id: '1920'}})-[r:HAS_ADDRESS]->(a:Address) RETURN p, r, a, a.cityName, a.streetName\n\n"
            "Q: Find the address of customer 310000108.\n"
            "A: MATCH (c:Customer {{id: '310000108'}})-[r:HAS_ADDRESS]->(a:Address) RETURN c, r, a\n\n"
            "Q: Show billing documents for order 740506\n"
            "A: MATCH (o:SalesOrder {{id: '740506'}})-[r1:HAS_ITEM]->(i:SalesOrderItem)<-[r2:FULFILLS]-(di:OutboundDeliveryItem)<-[r3:BILLS_FOR]-(bi:BillingDocumentItem)<-[r4:HAS_ITEM]-(b:BillingDocument) RETURN o, r1, i, r2, di, r3, bi, r4, b\n\n"
            "Question: {question}{repair_context}\n"
            "Cypher Query (one query, start with MATCH, end after RETURN):"
        )
    )
    chain = prompt | llm
    
    entities_str = "None"
    if state.get("discovered_entities"):
        entities_str = ", ".join([f"{e['id']} (Label: {e['labels'][0]})" for e in state["discovered_entities"]])

    res = chain.invoke({
        "schema": SCHEMA_CONTEXT, 
        "question": question, 
        "repair_context": repair_context,
        "entities": entities_str
    })
    raw_content = res.content.strip().replace("```cypher", "").replace("```", "").strip()
    
    # 1B Model Protection: Extract exactly one query by cutting off the generation after the first RETURN line
    valid_lines = []
    has_started = False
    for line in raw_content.split("\n"):
        line_s = line.strip()
        if not line_s:
            continue
        if line_s.upper().startswith("MATCH"):
            has_started = True
        if has_started:
            valid_lines.append(line_s)
            if "RETURN " in line_s.upper():
                break
    
    cypher = " ".join(valid_lines).strip()
    if not cypher.upper().startswith("MATCH"):
        cypher = raw_content # fallback if parser failed completely
    
    # Clean up any trailing semicolon
    if cypher.endswith(";"):
        cypher = cypher[:-1]
        
    return {"cypher_query": cypher, "error": None, "retry_count": current_retries + 1}


def validate_cypher(state: GraphState) -> GraphState:
    query = state.get("cypher_query", "").upper()
    unsafe_keywords = ["DELETE", "DETACH", "REMOVE", "SET", "MERGE", "CREATE", "DROP", "CALL"]
    
    for kw in unsafe_keywords:
        if f" {kw} " in f" {query} " or query.startswith(kw):
            return {"error": f"Unsafe query detected. Cannot execute operation containing {kw}."}
    
    return state


def execute_cypher(state: GraphState) -> GraphState:
    if state.get("error"):
        return state
        
    query = state["cypher_query"]
    print(f"Executing Cypher: {query}")
    try:
        driver = GraphDatabase.driver(NEO4J_URI, auth=NEO4J_AUTH)
        records = []
        with driver.session() as session:
            result = session.run(query)
            for record in result:
                # Process each value in the record to handle Nodes/Relationships/Paths
                processed_record = {}
                for key, value in record.items():
                    if hasattr(value, "labels"): # It's a Node
                        processed_record[key] = {
                            "id": value.get("id"),
                            "labels": list(value.labels),
                            "properties": dict(value)
                        }
                    elif hasattr(value, "type"): # It's a Relationship
                        processed_record[key] = {
                            "id": f"{value.start_node.get('id')}-{value.end_node.get('id')}",
                            "type": value.type,
                            "source": value.start_node.get("id"),
                            "target": value.end_node.get("id"),
                            "properties": dict(value)
                        }
                    elif hasattr(value, "nodes") and hasattr(value, "relationships"): # It's a Path
                        path_data = {"nodes": [], "relationships": []}
                        for node in value.nodes:
                            path_data["nodes"].append({
                                "id": node.get("id"),
                                "labels": list(node.labels),
                                "properties": dict(node)
                            })
                        for rel in value.relationships:
                            path_data["relationships"].append({
                                "id": f"{rel.start_node.get('id')}-{rel.end_node.get('id')}",
                                "type": rel.type,
                                "source": rel.start_node.get("id"),
                                "target": rel.end_node.get("id"),
                                "properties": dict(rel)
                            })
                        processed_record[key] = path_data
                    else:
                        processed_record[key] = value
                records.append(processed_record)
        driver.close()
        return {"query_results": records}
    except Exception as e:
        error_msg = str(e)
        if "429" in error_msg or "RESOURCE_EXHAUSTED" in error_msg:
            return {
                "final_response": "The AI is currently at its limit (Rate Limit). Please wait a few seconds and try again.",
                "intent": "error", # Set intent to error to bypass further processing
                "error": "Groq API Rate Limit Exceeded"
            }
        return {"error": error_msg}


def build_table_from_results(results: List[dict]):
    """Flatten Neo4j node/relationship results into clean table rows.
    Returns (rows: List[dict], columns: List[str])."""
    rows = []
    columns_set = []

    for record in results:
        row = {}
        for key, value in record.items():
            if value is None:
                continue
            if isinstance(value, dict):
                if "labels" in value and "properties" in value:
                    # It's a serialized Node
                    label = value["labels"][0] if value.get("labels") else key
                    props = value.get("properties", {})
                    for prop_k, prop_v in props.items():
                        col_name = f"{label}.{prop_k}"
                        row[col_name] = prop_v
                        if col_name not in columns_set:
                            columns_set.append(col_name)
                elif "nodes" in value and "relationships" in value:
                    # It's a Path — extract node properties from each node
                    for node in value.get("nodes", []):
                        label = node["labels"][0] if node.get("labels") else "Node"
                        for prop_k, prop_v in node.get("properties", {}).items():
                            col_name = f"{label}.{prop_k}"
                            row[col_name] = prop_v
                            if col_name not in columns_set:
                                columns_set.append(col_name)
                elif "type" in value and "source" in value and "target" in value:
                    # It's a Relationship — skip for table (shown in graph)
                    pass
                else:
                    # Generic dict
                    row[key] = str(value)
                    if key not in columns_set:
                        columns_set.append(key)
            else:
                # Primitive value
                row[key] = value
                if key not in columns_set:
                    columns_set.append(key)
        if row:
            rows.append(row)

    return rows, columns_set


def generate_response(state: GraphState) -> GraphState:
    import time
    time.sleep(1) # Small delay to avoid hitting 429 between nodes
    question = state.get("question", "")
    intent = state.get("intent")
    error = state.get("error")
    results = state.get("query_results")

    if intent == 'unsafe':
        return {"final_response": "I'm sorry, I cannot perform unsafe data modifications or deletions.", "table_data": []}
    if intent == 'general':
        return {"final_response": "I can only assist with queries related to the Order-to-Cash business graph domain.", "table_data": []}

    if not results or len(results) == 0:
        return {"final_response": "No matching records found.", "table_data": []}

    # --- Step 1: Build validated table from raw Neo4j results ---
    table_rows, table_columns = build_table_from_results(results)

    if not table_rows:
        return {"final_response": "No matching records found.", "table_data": []}

    # --- Step 2: Format table as text for the LLM prompt ---
    header = " | ".join(table_columns)
    separator = "-" * len(header)
    data_lines = []
    for row in table_rows[:30]:  # Cap at 30 rows to stay within token limits
        line = " | ".join(str(row.get(col, "")) for col in table_columns)
        data_lines.append(line)
    table_text = f"{header}\n{separator}\n" + "\n".join(data_lines)

    # --- Step 3: Strictly grounded prompt (RAG approach from deep-research-report) ---
    prompt = PromptTemplate.from_template(
        "You are answering a question about an Order-to-Cash business graph.\n"
        "The ONLY source of truth is the verified data table below retrieved from the Neo4j database.\n"
        "RULES:\n"
        "- Answer SOLELY based on values in the table. Do NOT invent, assume, or add any information not present.\n"
        "- Reference specific values (IDs, amounts, statuses) from the table in your answer.\n"
        "- If the table is empty or has no relevant data, respond exactly: 'No matching records found.'\n"
        "- Be concise and factual.\n\n"
        "Verified Data Table:\n"
        "{table_text}\n\n"
        "User Question: {question}\n"
        "Answer:"
    )
    chain = prompt | llm
    try:
        res = chain.invoke({"question": question, "table_text": table_text})
        return {"final_response": res.content.strip(), "table_data": table_rows}
    except Exception as e:
        if "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
            count = len(table_rows)
            return {
                "final_response": f"Found {count} records. AI rate limit reached — see the table and graph for details.",
                "table_data": table_rows
            }
        raise e


def build_graph():
    workflow = StateGraph(GraphState)
    
    workflow.add_node("detect_intent", detect_intent)
    workflow.add_node("discover_entities", discover_entities)
    workflow.add_node("generate_cypher", generate_cypher)
    workflow.add_node("validate_cypher", validate_cypher)
    workflow.add_node("execute_cypher", execute_cypher)
    workflow.add_node("generate_response", generate_response)
    
    workflow.set_entry_point("detect_intent")
    
    def condition_on_intent(state: GraphState):
        intent = state.get("intent")
        if intent == "domain_query":
            return "discover_entities"
        return "generate_response"
        
    workflow.add_conditional_edges(
        "detect_intent",
        condition_on_intent,
        {
            "discover_entities": "discover_entities",
            "generate_response": "generate_response"
        }
    )
    
    workflow.add_edge("discover_entities", "generate_cypher")
    workflow.add_edge("generate_cypher", "validate_cypher")
    
    def condition_after_execution(state: GraphState):
        # If execution failed and we haven't retried yet, go back to generate_cypher
        error = state.get("error")
        if error and isinstance(error, str) and "syntax" in error.lower():
            return "generate_cypher" 
        return "generate_response"

    def condition_on_validation(state: GraphState):
        if state.get("error"):
            return "generate_response"
        return "execute_cypher"
        
    workflow.add_conditional_edges(
        "validate_cypher",
        condition_on_validation,
        {
            "execute_cypher": "execute_cypher",
            "generate_response": "generate_response"
        }
    )
    
    workflow.add_conditional_edges(
        "execute_cypher",
        condition_after_execution,
        {
            "generate_cypher": "generate_cypher",
            "generate_response": "generate_response"
        }
    )
    workflow.add_edge("generate_response", END)
    
    return workflow.compile()

graph_agent = build_graph()

def invoke_agent(question: str) -> dict:
    initial_state = {"question": question}
    try:
        final_state = graph_agent.invoke(initial_state)
        return {
            "intent": final_state.get("intent"),
            "cypher_query": final_state.get("cypher_query"),
            "results": final_state.get("query_results"),
            "table": final_state.get("table_data"),   # Validated flat table for UI
            "response": final_state.get("final_response"),
            "error": final_state.get("error")
        }
    except Exception as e:
        error_msg = str(e)
        if "429" in error_msg or "RESOURCE_EXHAUSTED" in error_msg or "rate_limit" in error_msg:
            return {
                "response": "The AI is currently at its limit (Rate Limit). Please wait a minute and try again.",
                "intent": "error",
                "error": "Groq API Rate Limit Exceeded"
            }
        return {"error": error_msg, "response": f"An error occurred: {error_msg}"}
