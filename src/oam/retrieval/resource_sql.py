"""Owner-scoped retrieval for the current passages of Evidence Resources."""

from oam.db.eligibility import ELIGIBLE_PASSAGE_UNITS

NEIGHBOR_RADIUS = 3

_PAGE_VECTOR_SCOPE = """
    FROM resource_page_embeddings r
    JOIN users owner ON (owner.tenant_id,owner.user_id)=(r.tenant_id,r.user_id)
    JOIN evidence e ON (e.tenant_id,e.user_id,e.evidence_id)
                      =(r.tenant_id,r.user_id,r.evidence_id)
    WHERE (r.tenant_id,r.user_id)=(%(ann_tenant)s,%(ann_user)s)
      AND owner.state='active' AND owner.index_generation_id=r.generation_id
      AND r.generation_id=%(generation)s AND e.status='active'
"""

_PRIMARY_PAGE_VECTOR_RANK = (
    """
    SELECT r.tenant_id,r.user_id,r.evidence_id,r.page,e.source_id,e.source_version,
           r.embedding <=> %(vector)s::vector AS distance
    """
    + _PAGE_VECTOR_SCOPE
    + "AND r.kind IN ('image','text') ORDER BY distance,e.source_id,r.page"
)

_LAYOUT_PAGE_VECTOR_RANK = (
    """
    SELECT r.tenant_id,r.user_id,r.evidence_id,r.page,e.source_id,e.source_version,
           min(r.embedding <=> %(vector)s::vector) AS distance
    """
    + _PAGE_VECTOR_SCOPE
    + """
      AND (r.kind IN ('image','text') OR r.layout IS NOT NULL)
    GROUP BY r.tenant_id,r.user_id,r.evidence_id,r.page,e.source_id,e.source_version
    ORDER BY distance,e.source_id,r.page
    """
)

_PAGE_DENSE_TEMPLATE = (
    "WITH eligible AS NOT MATERIALIZED ("
    + ELIGIBLE_PASSAGE_UNITS
    + """
    )
    -- Walk pages in vector order and count only pages whose leader is still citable.
    SELECT {result}
    FROM ({ranked}) ranked
    CROSS JOIN LATERAL (
        SELECT {projection} FROM eligible u
        WHERE (u.tenant_id,u.user_id,u.source_id,u.source_version,u.evidence_id,
                COALESCE((u.locator->>'page')::integer,0))
            =(ranked.tenant_id,ranked.user_id,ranked.source_id,ranked.source_version,
              ranked.evidence_id,ranked.page)
          AND u.kind='resource_passage' AND u.origin='evidence' AND u.generation_id=%(generation)s
        {leader}
    ) lead
    ORDER BY ranked.distance,ranked.source_id,ranked.page
    LIMIT %(limit)s
    """
)

PAGE_RETRIEVAL_REVISION = """
    SELECT jsonb_build_array(
        index_generation_id,policy_epoch,accepted_seq,published_seq,projection_epoch
    ) AS revision
    FROM users WHERE (tenant_id,user_id)=(%(ann_tenant)s,%(ann_user)s) AND state='active'
"""


def _page_dense(ranked: str, *, groups: bool = False) -> str:
    if groups:
        return _PAGE_DENSE_TEMPLATE.format(
            ranked=ranked,
            result=f"lead.unit_ids, ({PAGE_RETRIEVAL_REVISION}) AS revision",
            projection="array_agg(u.unit_id ORDER BY u.ordinal,u.unit_id) AS unit_ids",
            leader="HAVING count(*)>0",
        )
    return _PAGE_DENSE_TEMPLATE.format(
        ranked=ranked,
        result="lead.unit_id",
        projection="u.unit_id",
        leader=(
            "ORDER BY array_position(%(lexical_ids)s::text[],u.unit_id) "
            "NULLS LAST,u.ordinal,u.unit_id LIMIT 1"
        ),
    )


PAGE_DENSE = _page_dense(_PRIMARY_PAGE_VECTOR_RANK)
PAGE_LAYOUT_DENSE = _page_dense(_LAYOUT_PAGE_VECTOR_RANK)
PAGE_DENSE_GROUPS = _page_dense(_PRIMARY_PAGE_VECTOR_RANK, groups=True)
PAGE_LAYOUT_DENSE_GROUPS = _page_dense(_LAYOUT_PAGE_VECTOR_RANK, groups=True)

PAGE_EVIDENCE = (
    "WITH eligible AS NOT MATERIALIZED ("
    + ELIGIBLE_PASSAGE_UNITS
    + """
    ), leaders AS MATERIALIZED (
        SELECT u.tenant_id,u.user_id,u.evidence_id,u.generation_id,u.unit_id,
               u.source_id,u.source_version,COALESCE(u.locator->>'page','0') AS page
        FROM eligible u JOIN users owner USING (tenant_id,user_id)
        WHERE u.unit_id=ANY(%(ids)s) AND u.kind='resource_passage' AND u.origin='evidence'
          AND u.generation_id=%(generation)s AND owner.index_generation_id=u.generation_id
    ), pdf_sources AS MATERIALIZED (
        SELECT DISTINCT lead.tenant_id,lead.user_id,lead.source_id,lead.source_version
        FROM leaders lead
        JOIN resource_page_embeddings r USING (tenant_id,user_id,evidence_id,generation_id)
        JOIN evidence e ON (e.tenant_id,e.user_id,e.evidence_id,e.source_id,e.source_version)
           =(lead.tenant_id,lead.user_id,lead.evidence_id,lead.source_id,lead.source_version)
        WHERE r.kind='image' AND r.page::text=lead.page AND e.status='active'
    ), pdf_filenames AS MATERIALIZED (
        -- The same uploaded filename applies to every candidate page of a source version.
        SELECT s.tenant_id,s.user_id,s.source_id,s.source_version, (
            SELECT upload.content_text::jsonb->>'filename'
            FROM evidence upload
            WHERE (upload.tenant_id,upload.user_id,upload.source_id,upload.source_version)
                 =(s.tenant_id,s.user_id,s.source_id,s.source_version)
              AND upload.status='active' AND upload.content_text IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM passages p WHERE (p.tenant_id,p.user_id,p.evidence_id)
                      =(upload.tenant_id,upload.user_id,upload.evidence_id)
              )
        ) AS filename FROM pdf_sources s
    )
    SELECT lead.unit_id,lead.source_id,lead.source_version,r.page,r.kind,
           CASE WHEN r.kind='text' THEN e.content_text ELSE pdf.text END AS text,
           CASE WHEN r.kind='image' THEN 1-(r.embedding <=> %(vector)s::vector) END AS image_score,
           units.score AS unit_score,
           CASE WHEN r.kind='image' THEN files.filename END AS filename
    FROM leaders lead
    JOIN resource_page_embeddings r USING (tenant_id,user_id,evidence_id,generation_id)
    JOIN evidence e ON (e.tenant_id,e.user_id,e.evidence_id,e.source_id,e.source_version)
        =(lead.tenant_id,lead.user_id,lead.evidence_id,lead.source_id,lead.source_version)
    LEFT JOIN pdf_filenames files
        ON (files.tenant_id,files.user_id,files.source_id,files.source_version)
         =(lead.tenant_id,lead.user_id,lead.source_id,lead.source_version)
    LEFT JOIN LATERAL (
        SELECT COALESCE(
            string_agg(
                CASE WHEN u.locator ? 'figure' THEN chr(10) || u.content_text
                     ELSE u.content_text END,
                '' ORDER BY u.ordinal,u.unit_id
            )
                FILTER (WHERE u.locator->>'extraction_method' IN ('native_text','mineru')),
            string_agg(u.content_text,chr(10) ORDER BY u.ordinal,u.unit_id)
                FILTER (WHERE u.locator->>'extraction_method'='vision')
        ) AS text
        FROM eligible u
        WHERE r.kind='image' AND (u.tenant_id,u.user_id,u.source_id,u.source_version,
              u.evidence_id,u.generation_id,u.locator->>'page')
            =(lead.tenant_id,lead.user_id,lead.source_id,lead.source_version,
              lead.evidence_id,lead.generation_id,lead.page)
          AND u.kind='resource_passage' AND u.origin='evidence'
    ) pdf ON true
    LEFT JOIN LATERAL (
        SELECT max(1-(u.embedding <=> %(vector)s::vector)) AS score
        FROM resource_page_embeddings u
        WHERE r.kind='image' AND %(vector)s::vector IS NOT NULL
          AND (u.tenant_id,u.user_id,u.evidence_id,u.generation_id,u.page)
            =(r.tenant_id,r.user_id,r.evidence_id,r.generation_id,r.page)
          AND u.kind='unit'
    ) units ON true
    WHERE r.kind IN ('image','text') AND r.page::text=lead.page AND e.status='active'
    ORDER BY array_position(%(ids)s,lead.unit_id)
    """
)

ONLY_PLAIN_TEXT = """
SELECT count(*) > 0 AND count(*) FILTER (
    WHERE s.input_role='evidence_resource' AND v.status='active' AND v.media_type='text/plain'
)=count(*) AS only_plain_text
FROM users owner JOIN sources s USING (tenant_id,user_id)
LEFT JOIN source_versions v ON (v.tenant_id,v.user_id,v.source_id,v.source_version)
    =(s.tenant_id,s.user_id,s.source_id,s.active_version)
WHERE (owner.tenant_id,owner.user_id)=(%(ann_tenant)s,%(ann_user)s)
  AND owner.state='active' AND owner.index_generation_id=%(generation)s
  AND s.status='active' AND s.input_role IN ('interaction','evidence_resource')
"""

# All paths bind the same active version, owner, generation and media type.
_CATALOG = """
WITH catalog AS (
    SELECT s.tenant_id,s.user_id,s.source_id,s.active_version AS source_version,v.byte_length
    FROM sources s JOIN source_versions v ON (v.tenant_id,v.user_id,v.source_id,v.source_version)
           =(s.tenant_id,s.user_id,s.source_id,s.active_version)
    JOIN users owner ON (owner.tenant_id,owner.user_id)=(s.tenant_id,s.user_id)
    WHERE (s.tenant_id,s.user_id)=(%(ann_tenant)s,%(ann_user)s)
      AND owner.state='active' AND owner.index_generation_id=%(generation)s
      AND s.status='active' AND s.input_role='evidence_resource'
      AND v.status='active' AND v.media_type='text/plain'
)
"""

_PASSAGES = (
    _CATALOG
    + ", eligible AS NOT MATERIALIZED ("
    + ELIGIBLE_PASSAGE_UNITS
    + """), text_units AS NOT MATERIALIZED (
        SELECT u.* FROM eligible u JOIN catalog c USING (tenant_id,user_id,source_id,source_version)
        WHERE u.kind='resource_passage' AND u.origin='evidence' AND u.generation_id=%(generation)s
    )
    """
)

FIRST_PASSAGE_ANCHOR = (
    _PASSAGES
    + "SELECT EXISTS(SELECT 1 FROM text_units u WHERE u.ordinal=0 AND ({predicate})) AS matched"
)

_QUERY = """
, query_terms AS MATERIALIZED (
    SELECT DISTINCT lexeme,oam_bm25_term_key(lexeme) AS term_key
    FROM unnest(tsvector_to_array(to_tsvector('english',%(english)s))
                || tsvector_to_array(to_tsvector('simple',%(simple)s))) AS words(lexeme)
)
"""

PAGE_LEXICAL = (
    "WITH eligible AS MATERIALIZED ("
    "SELECT u.tenant_id,u.user_id,u.unit_id,u.ordinal,u.source_id,u.evidence_id,"
    "u.generation_id,u.locator FROM ("
    + ELIGIBLE_PASSAGE_UNITS
    + "\n) u WHERE u.kind='resource_passage' AND u.origin='evidence' "
    "AND u.generation_id=%(generation)s\n)"
    + _QUERY
    + """
    , primary_pages AS MATERIALIZED (
        SELECT tenant_id,user_id,evidence_id,generation_id,page FROM resource_page_embeddings
        WHERE (tenant_id,user_id)=(%(ann_tenant)s,%(ann_user)s)
          AND generation_id=%(generation)s AND kind IN ('image','text')
    ), page_units AS MATERIALIZED (
        SELECT u.tenant_id,u.user_id,u.unit_id,u.ordinal,u.source_id,u.evidence_id,r.page
        FROM eligible u
        JOIN users owner USING (tenant_id,user_id)
        JOIN primary_pages r USING (tenant_id,user_id,evidence_id,generation_id)
        WHERE owner.index_generation_id=u.generation_id
          AND r.page::text=COALESCE(u.locator->>'page','0')
    ), sought AS MATERIALIZED (
        SELECT p.tenant_id,p.user_id,p.unit_id,p.lexeme,p.tf
        FROM query_terms q CROSS JOIN LATERAL (
            SELECT p.tenant_id,p.user_id,p.unit_id,p.lexeme,p.tf FROM bm25_postings p
            WHERE (p.term_key,p.lexeme)=(q.term_key,q.lexeme)
              AND (p.tenant_id,p.user_id,p.field)=(%(ann_tenant)s,%(ann_user)s,1)
            OFFSET 0
        ) p
    ), matches AS MATERIALIZED (
        SELECT u.evidence_id,u.page,u.source_id,u.unit_id,u.ordinal,p.lexeme,p.tf
        FROM sought p JOIN page_units u USING (tenant_id,user_id,unit_id)
    ), lengths AS MATERIALIZED (
        SELECT u.evidence_id,u.page,u.source_id,coalesce(sum(t.length),0) AS length
        FROM page_units u LEFT JOIN LATERAL (
            SELECT length FROM bm25_postings b
            WHERE (b.tenant_id,b.user_id,b.unit_id,b.field)=(u.tenant_id,u.user_id,u.unit_id,1)
            LIMIT 1
        ) t ON true
        WHERE EXISTS (SELECT 1 FROM matches)
        GROUP BY u.evidence_id,u.page,u.source_id
    ), corpus AS MATERIALIZED (SELECT count(*) AS n,avg(length) AS average FROM lengths),
    page_statistics AS (
        SELECT m.*,l.length AS page_length,
            sum(tf) OVER page_term AS page_tf,
            row_number() OVER (page_term ORDER BY m.unit_id) AS occurrence
        FROM matches m JOIN lengths l USING (evidence_id,page,source_id)
        WINDOW page_term AS (PARTITION BY m.evidence_id,m.page,m.lexeme)
    ), frequencies AS (
        SELECT *,count(*) FILTER (WHERE occurrence=1) OVER (PARTITION BY lexeme) AS df
        FROM page_statistics WHERE lexeme IS NOT NULL
    ), weighted AS (
        SELECT f.*,ln(1+(c.n-f.df+0.5)/(f.df+0.5))*f.page_tf*2.2 /
            (f.page_tf+1.2*(0.25+0.75*f.page_length/nullif(c.average,0))) AS score
        FROM frequencies f CROSS JOIN corpus c
    ), unit_scores AS (
        SELECT evidence_id,page,source_id,unit_id,ordinal,sum(score*tf/page_tf) AS contribution,
            sum(score) FILTER (WHERE occurrence=1) AS page_share
        FROM weighted GROUP BY evidence_id,page,source_id,unit_id,ordinal
    ), page_scores AS (
        SELECT *,sum(page_share) OVER (PARTITION BY evidence_id,page) AS score FROM unit_scores
    ), leads AS (
        SELECT DISTINCT ON (evidence_id,page) page,source_id,unit_id,score
        FROM page_scores ORDER BY evidence_id,page,contribution DESC,ordinal,unit_id
    )
    SELECT unit_id FROM leads ORDER BY score DESC,source_id,page LIMIT %(limit)s
    """
)

DOCUMENT_RANK = (
    _PASSAGES
    + _QUERY
    + """
    , corpus AS MATERIALIZED (SELECT count(*) AS n,avg(byte_length) AS avg_length FROM catalog),
    rare AS MATERIALIZED (
        SELECT q.term_key,q.lexeme FROM query_terms q JOIN bm25_term_stats t
            ON (t.term_key,t.lexeme)=(q.term_key,q.lexeme)
        WHERE (t.tenant_id,t.user_id,t.field)=(%(ann_tenant)s,%(ann_user)s,1)
        ORDER BY t.df,q.lexeme LIMIT 8
    ), sought AS MATERIALIZED (
        SELECT p.tenant_id,p.user_id,p.unit_id,r.lexeme,p.tf
        FROM rare r JOIN bm25_postings p ON (p.term_key,p.lexeme)=(r.term_key,r.lexeme)
        WHERE (p.tenant_id,p.user_id,p.field)=(%(ann_tenant)s,%(ann_user)s,1)
    ), source_terms AS MATERIALIZED (
        SELECT u.source_id,p.lexeme,sum(p.tf) AS tf
        FROM sought p JOIN text_units u USING (tenant_id,user_id,unit_id)
        GROUP BY u.source_id,p.lexeme
    ), weighted AS (
        SELECT source_id,tf,count(*) OVER (PARTITION BY lexeme) AS df FROM source_terms
    )
    SELECT w.source_id FROM weighted w JOIN catalog c USING(source_id) CROSS JOIN corpus a
    GROUP BY w.source_id ORDER BY
        sum(ln(1+(a.n-w.df+0.5)/(w.df+0.5))*w.tf*2.2 /
            (w.tf+1.2*(0.25+0.75*c.byte_length/nullif(a.avg_length,0)))) DESC,w.source_id
    LIMIT %(limit)s
    """
)

_SOURCE_EVIDENCE = """
JOIN evidence e ON (e.tenant_id,e.user_id,e.source_id,e.source_version,e.evidence_id)
    =(u.tenant_id,u.user_id,u.source_id,u.source_version,u.evidence_id) AND e.status='active'
"""

OPENINGS = (
    _CATALOG
    + """
    , wanted AS MATERIALIZED (
        SELECT u.tenant_id,u.user_id,u.unit_id,u.source_id,u.source_version,u.generation_id,
               u.evidence_id,u.passage_id,u.kind,u.origin
        FROM search_units u
        WHERE (u.tenant_id,u.user_id)=(%(ann_tenant)s,%(ann_user)s)
          AND u.unit_id=ANY(%(ids)s) AND u.generation_id=%(generation)s
          AND u.kind='resource_passage' AND u.origin='evidence'
    ), candidates AS MATERIALIZED (
    """
    + ELIGIBLE_PASSAGE_UNITS.replace("FROM search_units u", "FROM wanted u")
    + """
    ), originals AS MATERIALIZED (
        SELECT u.tenant_id,u.user_id,u.source_id,u.source_version,u.evidence_id,
               left(e.content_text,160) AS opening
        FROM (SELECT DISTINCT tenant_id,user_id,source_id,source_version,evidence_id
              FROM candidates) u JOIN catalog c USING (tenant_id,user_id,source_id,source_version)
    """
    + _SOURCE_EVIDENCE
    + """
    )
    SELECT c.unit_id,c.source_id,o.opening FROM candidates c JOIN originals o
      USING (tenant_id,user_id,source_id,source_version,evidence_id)
    """
)

# The caller supplies one seed per physical PDF page, or one per admitted text hit.
CONTEXT_MEMBERS = (
    "WITH eligible AS NOT MATERIALIZED ("
    + ELIGIBLE_PASSAGE_UNITS
    + """), seeds AS MATERIALIZED (
        SELECT u.tenant_id,u.user_id,u.source_id,u.source_version,u.evidence_id,u.generation_id,
               u.unit_id,u.ordinal,COALESCE(u.locator->>'page',(u.ordinal+delta)::text) AS position,
               CASE WHEN delta<>0 AND starts_with(u.locator->>'block','text:')
                    THEN u.content_text END AS inline_text
        FROM eligible u JOIN users owner USING (tenant_id,user_id)
        CROSS JOIN generate_series(-1,1) delta
        WHERE u.unit_id=ANY(%(ids)s) AND u.kind='resource_passage' AND u.origin='evidence'
          AND u.generation_id=owner.index_generation_id AND u.generation_id=%(generation)s
          AND (delta=0 OR NOT u.locator ? 'page')
    )
    SELECT s.unit_id AS seed_id,u.unit_id,greatest(s.ordinal,u.ordinal) AS last_ordinal,
           CASE WHEN s.inline_text IS NOT NULL AND (
               CASE WHEN u.ordinal<s.ordinal THEN right(u.content_text,1)||left(s.inline_text,1)
                    ELSE right(s.inline_text,1)||left(u.content_text,1) END
           ) !~ '[[:space:]]' THEN s.evidence_id END AS inline_id
    FROM seeds s JOIN eligible u
      USING (tenant_id,user_id,source_id,source_version,evidence_id,generation_id)
    WHERE u.kind='resource_passage' AND u.origin='evidence'
      AND u.locator->>'content_kind' IS DISTINCT FROM 'image'
      AND COALESCE(u.locator->>'page',u.ordinal::text)=s.position
    ORDER BY s.unit_id,u.ordinal,u.unit_id
    """
)

# Inline text has no offsets. Only return originals and their indexed prefixes
# when the indexed byte count leaves room for discarded whitespace.
INLINE_TEXT_GAPS = (
    "WITH eligible AS NOT MATERIALIZED ("
    + ELIGIBLE_PASSAGE_UNITS
    + """), gapped AS MATERIALIZED (
        SELECT e.tenant_id,e.user_id,e.source_id,e.source_version,e.evidence_id,w.last
        FROM unnest(%(evidence)s::text[],%(ordinals)s::int[]) w(evidence_id,last)
        JOIN evidence e USING (evidence_id)
        WHERE (e.tenant_id,e.user_id)=(%(ann_tenant)s,%(ann_user)s) AND e.status='active'
          AND octet_length(e.content_text) <> (
              SELECT sum(octet_length(u.content_text)) FROM search_units u
              WHERE (u.tenant_id,u.user_id,u.source_id,u.source_version,u.evidence_id)
                  = (e.tenant_id,e.user_id,e.source_id,e.source_version,e.evidence_id)
                AND u.generation_id=%(generation)s AND u.kind='resource_passage'
          )
    )
    SELECT p.ids,p.bodies,e.content_text AS original
    FROM gapped g JOIN evidence e USING (tenant_id,user_id,evidence_id)
    CROSS JOIN LATERAL (
        SELECT array_agg(u.unit_id ORDER BY u.ordinal) AS ids,
               array_agg(u.content_text ORDER BY u.ordinal) AS bodies
        FROM eligible u
        WHERE (u.tenant_id,u.user_id,u.source_id,u.source_version,u.evidence_id)
            = (g.tenant_id,g.user_id,g.source_id,g.source_version,g.evidence_id)
          AND u.generation_id=%(generation)s AND u.kind='resource_passage' AND u.origin='evidence'
          AND u.ordinal<=g.last
        HAVING count(*)>0
    ) p
    """
)

NEIGHBORS = (
    _PASSAGES
    + """
    , seeds AS MATERIALIZED (
        SELECT tenant_id,user_id,source_id,source_version,generation_id,unit_id,ordinal
        FROM text_units WHERE unit_id=ANY(%(ids)s)
    )
    SELECT DISTINCT ON (s.unit_id,n.ordinal) s.unit_id AS seed_id,n.unit_id
    FROM seeds s CROSS JOIN LATERAL (
        SELECT u.unit_id,u.ordinal FROM text_units u
        WHERE (u.tenant_id,u.user_id,u.source_id,u.source_version,u.generation_id)
            =(s.tenant_id,s.user_id,s.source_id,s.source_version,s.generation_id)
          AND u.ordinal BETWEEN s.ordinal-%(radius)s AND s.ordinal+%(radius)s
        -- Keep this range lookup on the seed's source index before joining eligible passages.
        OFFSET 0
    ) n
    ORDER BY s.unit_id,n.ordinal,(n.unit_id=s.unit_id) DESC,n.unit_id
    """
)

CLAUSE_RANK = (
    _PASSAGES
    + _QUERY
    + """
    , selected AS MATERIALIZED (
        SELECT tenant_id,user_id,source_id,source_version,evidence_id,unit_id,ordinal
        FROM text_units WHERE source_id=ANY(%(source_ids)s)
    ), openings AS MATERIALIZED (
        SELECT u.source_id,(regexp_match(e.content_text,
            '^(?:[^[:alnum:]]*[[:alnum:]]+){1,40}'))[1] AS opening
        FROM (SELECT DISTINCT ON (source_id) * FROM selected ORDER BY source_id,ordinal,unit_id) u
    """
    + _SOURCE_EVIDENCE
    + """
    ), terms AS MATERIALIZED (
        SELECT * FROM (
            SELECT t.*,count(*) FILTER (WHERE residual) OVER (PARTITION BY source_id) AS kept
            FROM (SELECT o.source_id,q.term_key,q.lexeme,
                NOT(q.lexeme=ANY(tsvector_to_array(to_tsvector('english',coalesce(o.opening,'')))
                     || tsvector_to_array(to_tsvector('simple',coalesce(o.opening,'')))))
                    AS residual
                FROM openings o CROSS JOIN query_terms q) t
        ) counted WHERE residual OR kept<2
    ), corpus AS (
        SELECT u.source_id,count(*) AS n,avg(coalesce(weight.length,0)) AS avg_length
        FROM selected u LEFT JOIN LATERAL (
            SELECT p.length FROM bm25_postings p
            WHERE (p.tenant_id,p.user_id,p.unit_id,p.field)=(u.tenant_id,u.user_id,u.unit_id,1)
            LIMIT 1
        ) weight ON true GROUP BY u.source_id
    ), hits AS (
        SELECT u.source_id,u.unit_id,u.ordinal,p.tf,p.length,
            count(*) OVER (PARTITION BY u.source_id,t.lexeme) AS df
        FROM selected u JOIN terms t USING (source_id)
        JOIN bm25_postings p ON (p.tenant_id,p.user_id,p.unit_id,p.term_key,p.lexeme,p.field)
            =(u.tenant_id,u.user_id,u.unit_id,t.term_key,t.lexeme,1)
    ), scores AS (
        SELECT source_id,unit_id,ordinal,
            sum(greatest(1e-6,ln((c.n-h.df+0.5)/(h.df+0.5)))*h.tf*2.2 /
                (h.tf+1.2*(0.25+0.75*h.length/nullif(c.avg_length,0)))) AS score
        FROM hits h JOIN corpus c USING(source_id) GROUP BY source_id,unit_id,ordinal
    ), ranked AS (
        SELECT source_id,unit_id,row_number() OVER
            (PARTITION BY source_id ORDER BY score DESC,ordinal,unit_id) AS position FROM scores
    )
    SELECT source_id,unit_id FROM ranked WHERE position<=%(limit)s ORDER BY source_id,position
    """
)


MARKDOWN_TERM_STATS = (
    _CATALOG
    + """, eligible AS MATERIALIZED (
        SELECT u.tenant_id,u.user_id,u.unit_id,u.source_id,u.source_version,
               u.evidence_id,u.locator FROM (
    """
    + ELIGIBLE_PASSAGE_UNITS
    + """
        ) u WHERE u.kind='resource_passage' AND u.origin='evidence'
          AND u.generation_id=%(generation)s
    ), text_markers AS MATERIALIZED (
        SELECT evidence_id,page::text AS page FROM resource_page_embeddings
        WHERE (tenant_id,user_id)=(%(ann_tenant)s,%(ann_user)s)
          AND generation_id=%(generation)s AND kind='text'
    ), markdown_units AS MATERIALIZED (
        SELECT u.tenant_id,u.user_id,u.unit_id,u.source_id FROM eligible u
        WHERE EXISTS (
            SELECT 1 FROM catalog c
            WHERE (c.tenant_id,c.user_id,c.source_id,c.source_version)
                =(u.tenant_id,u.user_id,u.source_id,u.source_version)
            OFFSET 0
        ) AND EXISTS (
            SELECT 1 FROM text_markers r
            WHERE (r.evidence_id,r.page)=(u.evidence_id,COALESCE(u.locator->>'page','0'))
        )
    ), requested AS MATERIALIZED (
        SELECT DISTINCT word FROM unnest(%(terms)s::text[]) words(word)
    ), term_lexemes AS MATERIALIZED (
        SELECT DISTINCT q.word,lexeme,oam_bm25_term_key(lexeme) AS term_key
        FROM requested q CROSS JOIN LATERAL unnest(
            ARRAY[q.word] || tsvector_to_array(to_tsvector('english',q.word))
        ) words(lexeme)
    ), sought AS MATERIALIZED (
        SELECT q.word,p.tenant_id,p.user_id,p.unit_id
        FROM term_lexemes q CROSS JOIN LATERAL (
            SELECT p.tenant_id,p.user_id,p.unit_id FROM bm25_postings p
            WHERE (p.term_key,p.lexeme)=(q.term_key,q.lexeme)
              AND (p.tenant_id,p.user_id,p.field)=(%(ann_tenant)s,%(ann_user)s,1)
            OFFSET 0
        ) p
    ), corpus AS (
        SELECT count(DISTINCT source_id) AS corpus_size FROM markdown_units
    ), frequencies AS (
        SELECT q.word,count(DISTINCT u.source_id) AS df
        FROM sought q JOIN markdown_units u USING (tenant_id,user_id,unit_id)
        GROUP BY q.word
    )
    SELECT c.corpus_size,q.word AS lexeme,coalesce(f.df,0) AS df
    FROM corpus c LEFT JOIN requested q ON true LEFT JOIN frequencies f USING (word)
    """
)
