import os
import requests
from neo4j import GraphDatabase
from dotenv import load_dotenv
from queries import (
    CREATE_VECTOR_INDEXES, UPDATE_PRODUCT_EMBEDDING, UPDATE_CUSTOMER_EMBEDDING
)

load_dotenv(r'c:\Users\jayes\Downloads\new_FDP\backend\.env')

URI = os.getenv("NEO4J_URI")
AUTH = (os.getenv("NEO4J_USER"), os.getenv("NEO4J_PASSWORD"))
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434/api/embeddings")

def get_embedding(text, model="phi3:mini"):
    if not text:
        return None
    try:
        response = requests.post(OLLAMA_URL, json={
            "model": model,
            "prompt": text
        })
        response.raise_for_status()
        return response.json()["embedding"]
    except Exception as e:
        print(f"Error getting embedding for '{text[:20]}...': {e}")
        return None

def populate():
    driver = GraphDatabase.driver(URI, auth=AUTH)
    
    # 1. Create Indexes
    with driver.session() as session:
        print("Creating vector indexes...")
        for query in CREATE_VECTOR_INDEXES:
            session.run(query)
    
    # 2. Process Products
    with driver.session() as session:
        print("Fetching products...")
        result = session.run("MATCH (p:Product) WHERE p.embedding IS NULL AND p.description IS NOT NULL RETURN p.id as id, p.description as description")
        batch = []
        for record in result:
            emb = get_embedding(record["description"])
            if emb:
                batch.append({"id": record["id"], "embedding": emb})
            
            if len(batch) >= 10:
                session.run(UPDATE_PRODUCT_EMBEDDING, batch=batch)
                print(f"Updated {len(batch)} product embeddings")
                batch = []
        if batch:
            session.run(UPDATE_PRODUCT_EMBEDDING, batch=batch)
            print(f"Updated {len(batch)} product embeddings (final)")

    # 3. Process Customers
    with driver.session() as session:
        print("Fetching customers...")
        result = session.run("MATCH (c:Customer) WHERE c.embedding IS NULL AND c.name IS NOT NULL RETURN c.id as id, c.name as name")
        batch = []
        for record in result:
            emb = get_embedding(record["name"])
            if emb:
                batch.append({"id": record["id"], "embedding": emb})
            
            if len(batch) >= 10:
                session.run(UPDATE_CUSTOMER_EMBEDDING, batch=batch)
                print(f"Updated {len(batch)} customer embeddings")
                batch = []
        if batch:
            session.run(UPDATE_CUSTOMER_EMBEDDING, batch=batch)
            print(f"Updated {len(batch)} customer embeddings (final)")

    driver.close()
    print("Embedding population complete.")

if __name__ == "__main__":
    populate()
