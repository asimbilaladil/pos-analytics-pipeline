-- Schema-only DDL of orders_v2 / payments_v2 / order_items_v2 (pg_dump --schema-only
-- --no-owner --no-privileges, 2026-11-29; no data). Used by the isolated tests so
-- migration 68's triggers run against the REAL columns, constraints and indexes.
--
-- PostgreSQL database dump
--


-- Dumped from database version 18.6 (Ubuntu 18.6-0ubuntu0.26.04.1)
-- Dumped by pg_dump version 18.6 (Ubuntu 18.6-0ubuntu0.26.04.1)

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: order_items_v2; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.order_items_v2 (
    id bigint NOT NULL,
    uuid uuid,
    order_id bigint NOT NULL,
    establishment_id integer NOT NULL,
    product_id integer,
    product_name character varying,
    quantity numeric DEFAULT 1,
    dining_option smallint,
    combo_product_id integer,
    combo_uuid uuid,
    price numeric DEFAULT 0,
    pure_sales numeric DEFAULT 0,
    tax_amount numeric DEFAULT 0,
    modifier_amount numeric DEFAULT 0,
    is_discounted boolean DEFAULT false,
    created_date timestamp with time zone NOT NULL,
    start_time timestamp with time zone,
    kitchen_completed timestamp with time zone,
    kitchen_seconds integer GENERATED ALWAYS AS (
CASE
    WHEN ((kitchen_completed IS NOT NULL) AND (start_time IS NOT NULL)) THEN (EXTRACT(epoch FROM (kitchen_completed - start_time)))::integer
    ELSE NULL::integer
END) STORED,
    is_voided boolean DEFAULT false,
    voided_date timestamp with time zone,
    voided_by_user_id integer,
    voided_reason character varying,
    deleted boolean DEFAULT false,
    deleted_date timestamp with time zone,
    ingested_at timestamp with time zone DEFAULT now(),
    ingestion_date date NOT NULL,
    ervc_type smallint,
    item_type smallint,
    initial_price numeric,
    discount_amount numeric,
    discount_reason text,
    discounted_by_user_id integer,
    cost numeric,
    exchanged boolean,
    void_ref_uuid uuid,
    updated_date timestamp with time zone
);


--
-- Name: orders_v2; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.orders_v2 (
    id bigint NOT NULL,
    uuid uuid,
    establishment_id integer NOT NULL,
    local_id character varying,
    created_date timestamp with time zone NOT NULL,
    updated_date timestamp with time zone,
    pickup_time timestamp with time zone,
    dining_option smallint,
    pos_mode character varying,
    final_total numeric DEFAULT 0,
    subtotal numeric DEFAULT 0,
    tax numeric DEFAULT 0,
    gratuity numeric DEFAULT 0,
    discount_total_amount numeric DEFAULT 0,
    closed boolean DEFAULT false,
    is_unpaid boolean DEFAULT false,
    deleted boolean DEFAULT false,
    is_discounted boolean DEFAULT false,
    web_order boolean DEFAULT false,
    customer_id integer,
    number_of_people smallint DEFAULT 0,
    ingested_at timestamp with time zone DEFAULT now(),
    ingestion_date date NOT NULL,
    created_by_user_id integer,
    updated_by_user_id integer,
    discount_amount numeric,
    discount_reason text,
    discounted_by_user_id integer,
    exchanged boolean,
    service_charge numeric,
    surcharge numeric,
    remaining_due numeric,
    notes text
);


--
-- Name: payments_v2; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.payments_v2 (
    id bigint NOT NULL,
    uuid uuid,
    order_id bigint NOT NULL,
    establishment_id integer,
    payment_type smallint,
    other_payment_type character varying(255),
    amount numeric,
    amount_authorized numeric,
    tip numeric,
    gratuity numeric,
    change numeric,
    refunded boolean,
    refund_transaction_id character varying(255),
    transaction_id character varying(255),
    transaction_status character varying(100),
    transaction_captured boolean,
    processor_accepted boolean,
    card_type smallint,
    online boolean,
    source_type smallint,
    executed boolean,
    deleted boolean,
    exchanged boolean,
    station_id integer,
    payment_date timestamp with time zone,
    created_date timestamp with time zone,
    updated_date timestamp with time zone,
    created_by_user_id integer,
    updated_by_user_id integer,
    ingested_at timestamp with time zone DEFAULT now(),
    ingestion_date date
);


--
-- Name: order_items_v2 order_items_v2_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.order_items_v2
    ADD CONSTRAINT order_items_v2_pkey PRIMARY KEY (id);


--
-- Name: orders_v2 orders_v2_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.orders_v2
    ADD CONSTRAINT orders_v2_pkey PRIMARY KEY (id);


--
-- Name: payments_v2 payments_v2_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.payments_v2
    ADD CONSTRAINT payments_v2_pkey PRIMARY KEY (id);


--
-- Name: ix_oiv2_combo; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_oiv2_combo ON public.order_items_v2 USING btree (combo_product_id);


--
-- Name: ix_oiv2_est_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_oiv2_est_created ON public.order_items_v2 USING btree (establishment_id, created_date);


--
-- Name: ix_oiv2_kitchen_speed; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_oiv2_kitchen_speed ON public.order_items_v2 USING btree (kitchen_seconds);


--
-- Name: ix_oiv2_live_price_hist; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_oiv2_live_price_hist ON public.order_items_v2 USING btree (created_date, product_id) INCLUDE (initial_price, price, quantity, product_name, establishment_id) WHERE ((deleted IS NOT TRUE) AND (is_voided IS NOT TRUE) AND (initial_price IS NOT NULL));


--
-- Name: ix_oiv2_order_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_oiv2_order_id ON public.order_items_v2 USING btree (order_id);


--
-- Name: ix_oiv2_order_id_live; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_oiv2_order_id_live ON public.order_items_v2 USING btree (order_id) WHERE ((deleted IS NOT TRUE) AND (is_voided IS NOT TRUE));


--
-- Name: ix_oiv2_price_month; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_oiv2_price_month ON public.order_items_v2 USING btree (date_trunc('month'::text, (created_date AT TIME ZONE 'America/Chicago'::text))) WHERE ((deleted IS NOT TRUE) AND (is_voided IS NOT TRUE) AND (initial_price IS NOT NULL));


--
-- Name: ix_oiv2_product_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_oiv2_product_created ON public.order_items_v2 USING btree (product_id, created_date);


--
-- Name: ix_oiv2_voided; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_oiv2_voided ON public.order_items_v2 USING btree (is_voided);


--
-- Name: ix_orders_v2_closed; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_orders_v2_closed ON public.orders_v2 USING btree (closed);


--
-- Name: ix_orders_v2_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_orders_v2_created ON public.orders_v2 USING btree (created_date);


--
-- Name: ix_orders_v2_customer; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_orders_v2_customer ON public.orders_v2 USING btree (customer_id);


--
-- Name: ix_orders_v2_customer_live; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_orders_v2_customer_live ON public.orders_v2 USING btree (customer_id, establishment_id) WHERE ((customer_id IS NOT NULL) AND (deleted IS NOT TRUE) AND (final_total > (0)::numeric));


--
-- Name: ix_orders_v2_dining_option; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_orders_v2_dining_option ON public.orders_v2 USING btree (dining_option);


--
-- Name: ix_orders_v2_est_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_orders_v2_est_created ON public.orders_v2 USING btree (establishment_id, created_date);


--
-- Name: ix_orders_v2_est_updated; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_orders_v2_est_updated ON public.orders_v2 USING btree (establishment_id, updated_date);


--
-- Name: ix_orders_v2_updated; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_orders_v2_updated ON public.orders_v2 USING btree (updated_date);


--
-- Name: ix_pv2_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_pv2_created ON public.payments_v2 USING btree (created_date);


--
-- Name: ix_pv2_est_date; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_pv2_est_date ON public.payments_v2 USING btree (establishment_id, payment_date);


--
-- Name: ix_pv2_order; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_pv2_order ON public.payments_v2 USING btree (order_id);


--
-- Name: ix_pv2_refunded; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_pv2_refunded ON public.payments_v2 USING btree (refunded) WHERE (refunded = true);


--
-- Name: ix_pv2_updated; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_pv2_updated ON public.payments_v2 USING btree (updated_date);


--
-- Name: order_items_v2 order_items_v2_combo_product_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.order_items_v2
    ADD CONSTRAINT order_items_v2_combo_product_id_fkey FOREIGN KEY (combo_product_id) REFERENCES public.products(id);


--
-- Name: order_items_v2 order_items_v2_dining_option_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.order_items_v2
    ADD CONSTRAINT order_items_v2_dining_option_fkey FOREIGN KEY (dining_option) REFERENCES public.dining_channels(id);


--
-- Name: order_items_v2 order_items_v2_establishment_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.order_items_v2
    ADD CONSTRAINT order_items_v2_establishment_id_fkey FOREIGN KEY (establishment_id) REFERENCES public.establishments(id);


--
-- Name: order_items_v2 order_items_v2_order_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.order_items_v2
    ADD CONSTRAINT order_items_v2_order_id_fkey FOREIGN KEY (order_id) REFERENCES public.orders_v2(id);


--
-- Name: order_items_v2 order_items_v2_product_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.order_items_v2
    ADD CONSTRAINT order_items_v2_product_id_fkey FOREIGN KEY (product_id) REFERENCES public.products(id);


--
-- Name: orders_v2 orders_v2_dining_option_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.orders_v2
    ADD CONSTRAINT orders_v2_dining_option_fkey FOREIGN KEY (dining_option) REFERENCES public.dining_channels(id);


--
-- Name: orders_v2 orders_v2_establishment_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.orders_v2
    ADD CONSTRAINT orders_v2_establishment_id_fkey FOREIGN KEY (establishment_id) REFERENCES public.establishments(id);


--
-- Name: payments_v2 payments_v2_establishment_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.payments_v2
    ADD CONSTRAINT payments_v2_establishment_id_fkey FOREIGN KEY (establishment_id) REFERENCES public.establishments(id);


--
-- PostgreSQL database dump complete
--


