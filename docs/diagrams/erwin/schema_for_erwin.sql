-- Clean DDL extracted strictly from schema.sql (CREATE TABLE + PK/FK only, without PL/pgSQL functions/triggers)
-- for erwin Data Modeler: Actions -> Reverse Engineer -> Script File (Target DBMS: PostgreSQL / ODBC / ANSI SQL)

CREATE TABLE users (
    id integer NOT NULL,
    email character varying(120) NOT NULL,
    password_hash character varying(256) NOT NULL,
    full_name character varying(150) NOT NULL,
    role character varying(50) NOT NULL,
    company character varying(150),
    tour_seen_at timestamp with time zone,
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT users_pkey PRIMARY KEY (id)
);

CREATE TABLE audit_projects (
    id bigint NOT NULL,
    user_id integer NOT NULL,
    title character varying(255) NOT NULL,
    status character varying(50) NOT NULL,
    match_rate numeric(5,2) NOT NULL,
    total_positions integer NOT NULL,
    created_at timestamp with time zone NOT NULL,
    object_name character varying(255),
    vor_filename character varying(255),
    lsr_filename character varying(255),
    matched_count integer NOT NULL,
    discrepancy_count integer NOT NULL,
    total_financial_risk numeric(14,2) NOT NULL,
    CONSTRAINT audit_projects_pkey PRIMARY KEY (id)
);

CREATE TABLE documents (
    id bigint NOT NULL,
    project_id bigint NOT NULL,
    doc_type character varying(50) NOT NULL,
    filename character varying(255) NOT NULL,
    row_count integer NOT NULL,
    uploaded_at timestamp with time zone NOT NULL,
    CONSTRAINT documents_pkey PRIMARY KEY (id)
);

CREATE TABLE match_results (
    id bigint NOT NULL,
    project_id bigint NOT NULL,
    vor_num character varying(50),
    lsr_num character varying(50),
    upper_status character varying(50) NOT NULL,
    detail_class character varying(100),
    text_sim numeric(5,4),
    qty_vor numeric(14,3),
    qty_lsr numeric(14,3),
    unit_price numeric(14,2),
    financial_risk numeric(14,2) NOT NULL,
    formulation_warn boolean NOT NULL,
    user_decision character varying(50),
    row_num integer NOT NULL,
    vor_name text NOT NULL,
    lsr_name text,
    code character varying(100),
    unit character varying(50),
    is_ai boolean NOT NULL,
    explanation text,
    CONSTRAINT match_results_pkey PRIMARY KEY (id),
    CONSTRAINT uq_match_results_id_project UNIQUE (id, project_id)
);

CREATE TABLE llm_logs (
    id bigint NOT NULL,
    project_id bigint NOT NULL,
    match_result_id bigint,
    vor_name text,
    decision text NOT NULL,
    confidence numeric(5,4) NOT NULL,
    prompt_tokens integer,
    completion_tokens integer,
    cost_rub numeric(14,6),
    created_at timestamp with time zone NOT NULL,
    CONSTRAINT llm_logs_pkey PRIMARY KEY (id)
);

ALTER TABLE audit_projects
    ADD CONSTRAINT audit_projects_user_id_fkey
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE RESTRICT;

ALTER TABLE documents
    ADD CONSTRAINT documents_project_id_fkey
    FOREIGN KEY (project_id) REFERENCES audit_projects(id) ON DELETE CASCADE;

ALTER TABLE match_results
    ADD CONSTRAINT match_results_project_id_fkey
    FOREIGN KEY (project_id) REFERENCES audit_projects(id) ON DELETE CASCADE;

ALTER TABLE llm_logs
    ADD CONSTRAINT llm_logs_project_id_fkey
    FOREIGN KEY (project_id) REFERENCES audit_projects(id) ON DELETE CASCADE;

ALTER TABLE llm_logs
    ADD CONSTRAINT fk_llm_logs_match_result_project
    FOREIGN KEY (match_result_id, project_id) REFERENCES match_results(id, project_id) ON DELETE SET NULL;
