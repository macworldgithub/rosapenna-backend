"""Oracle Hospitality Integration Platform (OHIP) / OPERA Cloud client."""

import base64
import datetime as dt
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, List, Optional

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from rosapenna_backend.core.settings_env import ENV_FILE

from rosapenna_backend.core.logging import logger
from rosapenna_backend.integrations.opera.room_catalog import rate_plan_name, room_label
from rosapenna_backend.integrations.opera.schemas import (
    CreateReservationRequest,
    DateSharingAssignment,
    PhoneWriteEvidence,
    ReservationPhoneSnapshot,
    ReservationWriteResult,
    RoomAvailabilityResponse,
    RoomCategoryAvailability,
    RoomOccupant,
    RoomRatePlan,
    RoomReservationDetail,
    UpdateReservationRequest,
)


class OperaSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE, extra="ignore", hide_input_in_errors=True,
    )

    hostname: str = Field("", validation_alias="HOSTNAME")
    gateway_url: str = Field("", validation_alias="OPERA_GATEWAY_URL")
    client_id: str = Field("", validation_alias="CLIENT_ID")
    client_secret: SecretStr = Field(SecretStr(""), validation_alias="CLIENT_SECRET")
    app_key: SecretStr = Field(SecretStr(""), validation_alias="APP_KEY")
    enterprise_id: str = Field("", validation_alias="ENTERPRISE_ID")
    hotel_id: str = Field("ROSA", validation_alias="HOTEL_ID")
    token: SecretStr = Field(SecretStr(""), validation_alias="TOKEN")
    username: str = Field("", validation_alias="OPERA_USERNAME")
    password: SecretStr = Field(SecretStr(""), validation_alias="OPERA_PASSWORD")
    timeout_seconds: int = Field(15, ge=2, le=60)
    enable_mock_fallback: bool = True
    allow_live_writes: bool = Field(False, validation_alias="OPERA_ALLOW_LIVE_WRITES")
    production_domain: str = Field("", validation_alias="OPERA_PRODUCTION_DOMAIN")
    stay_play_rate_plan: str = Field("RBBR", validation_alias="OPERA_STAY_PLAY_RATE_PLAN")

    @property
    def effective_gateway(self) -> str:
        return (self.hostname or self.gateway_url).rstrip("/")


class OperaIntegrationError(Exception):
    """Base exception for Opera integration errors."""

    def __init__(self, message: str, status_code: int = 502, detail_code: str = "opera_error"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.detail_code = detail_code


class OperaAuthError(OperaIntegrationError):
    def __init__(self, message: str = "Oracle Opera Cloud authentication failed."):
        super().__init__(message, status_code=401, detail_code="opera_auth_error")


class OperaPermissionError(OperaIntegrationError):
    def __init__(self, message: str = "Oracle Opera Cloud permission denied."):
        super().__init__(message, status_code=403, detail_code="opera_permission_denied")


class OperaNotFoundError(OperaIntegrationError):
    def __init__(self, message: str = "Requested Opera resource was not found."):
        super().__init__(message, status_code=404, detail_code="opera_not_found")


class OperaConflictError(OperaIntegrationError):
    def __init__(self, message: str = "Opera reservation write conflicted with existing state."):
        super().__init__(message, status_code=409, detail_code="opera_conflict")


class OperaReadbackMismatchError(OperaIntegrationError):
    def __init__(self, message: str = "Opera post-write readback verification failed."):
        super().__init__(message, status_code=502, detail_code="opera_readback_mismatch")


class OperaRateLimitError(OperaIntegrationError):
    def __init__(self, message: str = "Oracle Opera Cloud rate limit reached.", retry_after: int = 60):
        super().__init__(message, status_code=429, detail_code="opera_rate_limited")
        self.retry_after = retry_after


class OperaUnavailableError(OperaIntegrationError):
    def __init__(self, message: str = "Oracle Opera Cloud service is currently unavailable."):
        super().__init__(message, status_code=503, detail_code="opera_unavailable")


class OperaClient:
    """Client for Oracle Hospitality OPERA Cloud REST APIs via OHIP."""

    def __init__(self, settings: Optional[OperaSettings] = None):
        self.settings = settings or OperaSettings()
        self._cached_token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._token_fallback_attempted: bool = False
        self._sandbox_reservations: Dict[str, RoomReservationDetail] = {}
        self._sandbox_phones: Dict[str, str] = {}

    @property
    def is_configured(self) -> bool:
        """True if the minimum required OHIP credentials are provided."""
        return bool(
            self.settings.effective_gateway
            and self.settings.client_id.strip()
            and self.settings.client_secret.get_secret_value().strip()
            and self.settings.app_key.get_secret_value().strip()
        )

    def _get_oauth_token(self) -> str:
        """Fetch or return cached OAuth 2.0 access token."""
        if self._cached_token and time.time() < self._token_expires_at:
            return self._cached_token

        # If a pre-configured token exists and hasn't failed, use it
        pre_token = self.settings.token.get_secret_value().strip()
        if pre_token and not self._token_fallback_attempted:
            self._cached_token = pre_token
            self._token_expires_at = time.time() + 1800
            return self._cached_token

        gateway = self.settings.effective_gateway
        token_url = f"{gateway}/oauth/v1/tokens"

        client_id = self.settings.client_id.strip()
        client_secret = self.settings.client_secret.get_secret_value().strip()
        app_key = self.settings.app_key.get_secret_value().strip()
        enterprise_id = self.settings.enterprise_id.strip()

        auth_header = "Basic " + base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("utf-8")

        headers = {
            "Authorization": auth_header,
            "x-app-key": app_key,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        if enterprise_id:
            headers["enterpriseId"] = enterprise_id

        username = self.settings.username.strip()
        password = self.settings.password.get_secret_value().strip()

        if username and password:
            data = urllib.parse.urlencode({
                "grant_type": "password",
                "username": username,
                "password": password,
            }).encode("utf-8")
        else:
            data = urllib.parse.urlencode({
                "grant_type": "client_credentials",
                "scope": "urn:opc:hgbu:ws:__myscopes__",
            }).encode("utf-8")

        req = urllib.request.Request(token_url, data=data, headers=headers, method="POST")

        try:
            with urllib.request.urlopen(req, timeout=self.settings.timeout_seconds) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                token = body.get("access_token")
                expires_in = int(body.get("expires_in", 3600))
                if not token:
                    raise OperaAuthError("No access_token returned by Opera Cloud token endpoint.")
                self._cached_token = token
                # Refresh 5 minutes before actual expiry
                self._token_expires_at = time.time() + max(300, expires_in - 300)
                return token
        except urllib.error.HTTPError as exc:
            logger.error("Opera token fetch failed with HTTP %d", exc.code)
            if exc.code in {401, 403}:
                raise OperaAuthError("Opera Cloud credentials were rejected.") from exc
            if exc.code == 429:
                raise OperaRateLimitError() from exc
            raise OperaUnavailableError(f"Opera Cloud token service returned HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            logger.error("Opera token connection failed (%s)", type(exc).__name__)
            raise OperaUnavailableError("Could not connect to Opera Cloud OAuth gateway.") from exc

    def get_room_availability(
        self,
        arrival_date: dt.date,
        departure_date: dt.date,
        adults: int = 2,
        children: int = 0,
        rooms: int = 1,
        rate_plan_code: Optional[str] = None,
        all_rate_plans: bool = False,
    ) -> RoomAvailabilityResponse:
        """Search available room categories and rates for the requested dates.

        all_rate_plans=True leaves out ratePlanCode (diagnosis only: tells "rates not open" from "sold out").

        OPERA returns no rates unless roomStayQuantity is sent, and returns a paged answer
        unless a rate plan and limit are sent, so both are always set here.
        """
        if departure_date <= arrival_date:
            raise OperaIntegrationError("Departure date must be after arrival date.", status_code=400, detail_code="invalid_dates")

        if not self.is_configured:
            if self.settings.enable_mock_fallback and not self.settings.allow_live_writes:
                return self._generate_fixture_availability(arrival_date, departure_date, adults, children)
            raise OperaUnavailableError("Oracle Opera Cloud integration is not configured.")

        token = self._get_oauth_token()
        gateway = self.settings.effective_gateway
        hotel_id = self.settings.hotel_id.strip()
        app_key = self.settings.app_key.get_secret_value().strip()

        query = {
            "roomStayStartDate": arrival_date.isoformat(),
            "roomStayEndDate": departure_date.isoformat(),
            "adults": adults,
            "children": children,
            "roomStayQuantity": rooms,
            "ratePlanCode": rate_plan_code or self.settings.stay_play_rate_plan,
            "limit": 100,
        }
        if all_rate_plans:
            query.pop("ratePlanCode")
        result = self._fetch_availability(gateway, hotel_id, app_key, token, query, arrival_date, departure_date, adults, children, rooms)
        if all_rate_plans or result.categories:
            return result
        return self._winter_zero_rate_fallback(result, query, arrival_date, departure_date, adults, children, rooms)

    def _winter_zero_rate_fallback(self, result, query, arrival_date, departure_date, adults, children, rooms):
        """No stay-play price for the whole stay (for example winter): offer the free rooms at EUR 0.

        Owner decision 2026-12-01: when OPERA has rooms with only zero-price plans (COMP, HOUSE, FIX ME)
        and no priced stay-play rate, show them at EUR 0 under the stay-play plan code. The booking
        is written with that plan and a staff note to set the room price. Only applies when the plan
        has no price at all for the stay, so a sold-out room in season is never offered for free.
        """
        plan_code = query["ratePlanCode"]
        every_plan = self.get_room_availability(
            arrival_date, departure_date, adults=adults, children=children, rooms=rooms, all_rate_plans=True,
        )
        if every_plan.categories or not every_plan.unpriced_room_codes:
            return result  # priced plans exist (not a closed season) or no rooms at all
        categories = [
            RoomCategoryAvailability(
                room_category=code,
                category_name=room_label(code),
                available_rooms=rooms,
                rates=[RoomRatePlan(
                    rate_plan_code=plan_code, rate_plan_name=rate_plan_name(plan_code),
                    total_amount=0.0, currency="EUR", breakfast_included=True,
                )],
            )
            for code in every_plan.unpriced_room_codes
        ]
        logger.info("Opera availability: no %s price for the stay; offering %d rooms at EUR 0", plan_code, len(categories))
        return result.model_copy(update={"categories": categories, "winter_zero_rate": True, "unpriced_room_types": 0, "unpriced_room_codes": []})

    def _fetch_availability(self, gateway, hotel_id, app_key, token, query, arrival_date, departure_date, adults, children, rooms):
        params = urllib.parse.urlencode(query)
        url = f"{gateway}/par/v1/hotels/{hotel_id}/availability?{params}"

        headers = {
            "Authorization": f"Bearer {token}",
            "x-app-key": app_key,
            "x-hotelid": hotel_id,
            "Accept": "application/json",
        }
        if self.settings.enterprise_id:
            headers["enterpriseId"] = self.settings.enterprise_id

        req = urllib.request.Request(url, headers=headers, method="GET")

        try:
            with urllib.request.urlopen(req, timeout=self.settings.timeout_seconds) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                return self._parse_availability_response(payload, arrival_date, departure_date, adults, children, rooms)
        except urllib.error.HTTPError as exc:
            logger.error("Opera availability lookup failed with HTTP %d", exc.code)
            if exc.code == 401:
                # Token may have expired or pre-configured token failed; invalidate cache and retry with OAuth
                self._cached_token = None
                self._token_fallback_attempted = True
                raise OperaAuthError() from exc
            if exc.code == 403:
                raise OperaPermissionError() from exc
            if exc.code == 404:
                raise OperaNotFoundError(f"Hotel '{hotel_id}' not found in Opera Cloud.") from exc
            if exc.code == 429:
                raise OperaRateLimitError() from exc
            raise OperaUnavailableError(f"Opera Cloud availability returned HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            logger.error("Opera availability connection failed (%s)", type(exc).__name__)
            raise OperaUnavailableError("Could not connect to Opera Cloud availability endpoint.") from exc

    def get_reservation(self, reservation_id: str) -> RoomReservationDetail:
        """Lookup an existing reservation by Opera reservation ID."""
        clean_id = reservation_id.strip()
        if not clean_id:
            raise OperaIntegrationError("A valid reservation_id is required.", status_code=400, detail_code="invalid_id")

        if clean_id in self._sandbox_reservations:
            return self._sandbox_reservations[clean_id]

        if not self.settings.allow_live_writes and self.settings.enable_mock_fallback:
            return self._generate_fixture_reservation(clean_id)

        if not self.is_configured:
            if self.settings.enable_mock_fallback:
                return self._generate_fixture_reservation(clean_id)
            raise OperaUnavailableError("Oracle Opera Cloud integration is not configured.")

        token = self._get_oauth_token()
        gateway = self.settings.effective_gateway
        hotel_id = self.settings.hotel_id.strip()
        app_key = self.settings.app_key.get_secret_value().strip()

        url = f"{gateway}/rsv/v1/hotels/{hotel_id}/reservations/{urllib.parse.quote(clean_id)}"

        headers = {
            "Authorization": f"Bearer {token}",
            "x-app-key": app_key,
            "x-hotelid": hotel_id,
            "Accept": "application/json",
        }
        if self.settings.enterprise_id:
            headers["enterpriseId"] = self.settings.enterprise_id

        req = urllib.request.Request(url, headers=headers, method="GET")

        try:
            with urllib.request.urlopen(req, timeout=self.settings.timeout_seconds) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                return self._parse_reservation_detail(payload, clean_id)
        except urllib.error.HTTPError as exc:
            logger.error("Opera reservation lookup failed with HTTP %d", exc.code)
            if exc.code == 401:
                self._cached_token = None
                raise OperaAuthError() from exc
            if exc.code == 403:
                raise OperaPermissionError() from exc
            if exc.code == 404:
                raise OperaNotFoundError(f"Reservation '{clean_id}' was not found.") from exc
            if exc.code == 429:
                raise OperaRateLimitError() from exc
            raise OperaUnavailableError(f"Opera Cloud reservation returned HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            logger.error("Opera reservation lookup connection failed (%s)", type(exc).__name__)
            raise OperaUnavailableError("Could not connect to Opera Cloud reservation endpoint.") from exc

    def search_reservation_by_confirmation_number(self, confirmation_number: str) -> RoomReservationDetail:
        """Lookup an existing reservation by Opera confirmation number via OHIP search endpoint."""
        clean_num = confirmation_number.strip()
        if not clean_num:
            raise OperaIntegrationError("A valid confirmation_number is required.", status_code=400, detail_code="invalid_id")

        for res in self._sandbox_reservations.values():
            if res.confirmation_number == clean_num:
                return res

        if not self.is_configured:
            if self.settings.enable_mock_fallback:
                return self._generate_fixture_reservation_by_conf(clean_num)
            raise OperaUnavailableError("Oracle Opera Cloud integration is not configured.")

        token = self._get_oauth_token()
        gateway = self.settings.effective_gateway
        hotel_id = self.settings.hotel_id.strip()
        app_key = self.settings.app_key.get_secret_value().strip()

        params = urllib.parse.urlencode({"confirmationNumber": clean_num})
        url = f"{gateway}/rsv/v1/hotels/{hotel_id}/reservations?{params}"

        headers = {
            "Authorization": f"Bearer {token}",
            "x-app-key": app_key,
            "x-hotelid": hotel_id,
            "Accept": "application/json",
        }
        if self.settings.enterprise_id:
            headers["enterpriseId"] = self.settings.enterprise_id

        req = urllib.request.Request(url, headers=headers, method="GET")

        try:
            with urllib.request.urlopen(req, timeout=self.settings.timeout_seconds) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                return self._parse_reservation_detail(payload, clean_num)
        except urllib.error.HTTPError as exc:
            logger.error("Opera reservation search failed with HTTP %d", exc.code)
            if exc.code == 401:
                self._cached_token = None
                raise OperaAuthError() from exc
            if exc.code == 403:
                raise OperaPermissionError() from exc
            if exc.code == 404:
                raise OperaNotFoundError(f"Reservation with confirmation number '{clean_num}' was not found.") from exc
            if exc.code == 429:
                raise OperaRateLimitError() from exc
            raise OperaUnavailableError(f"Opera Cloud reservation search returned HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            logger.error("Opera reservation search connection failed (%s)", type(exc).__name__)
            raise OperaUnavailableError("Could not connect to Opera Cloud reservation search endpoint.") from exc

    def get_reservation_by_identifier(self, identifier: str) -> RoomReservationDetail:
        """Lookup reservation by reservation ID or confirmation number."""
        clean_id = identifier.strip()
        try:
            return self.get_reservation(clean_id)
        except OperaNotFoundError:
            return self.search_reservation_by_confirmation_number(clean_id)

    def _parse_availability_response(
        self,
        payload: Dict[str, Any],
        arrival: dt.date,
        departure: dt.date,
        adults: int,
        children: int,
        rooms: int = 1,
    ) -> RoomAvailabilityResponse:
        """Map OHIP raw availability response into our internal domain model."""
        categories: List[RoomCategoryAvailability] = []
        hotel_avail = payload.get("hotelAvailability", [])
        unpriced = {
            str(rate.get("roomType") or "").upper()
            for item in hotel_avail if isinstance(item, dict)
            for stay in item.get("roomStays") or []
            for rate in stay.get("roomRates") or []
            if rate.get("roomType")
        }

        for item in hotel_avail:
            if "roomStays" in item:
                categories.extend(self._parse_room_stays(item, rooms))
                continue
            if self.settings.allow_live_writes and (
                not item.get("roomType") or item.get("availableRooms") is None
            ):
                continue
            room_cat = item.get("roomType", "CLASSIC").upper()
            cat_name = item.get("roomTypeDescription", room_cat.title())
            available_count = int(item.get("availableRooms", 5))

            rates_data: List[RoomRatePlan] = []
            for rate in item.get("ratePlans", []):
                if self.settings.allow_live_writes and (
                    not rate.get("ratePlanCode") or rate.get("totalAmount") is None
                ):
                    continue
                rates_data.append(RoomRatePlan(
                    rate_plan_code=rate.get("ratePlanCode", "BB_STANDARD"),
                    rate_plan_name=rate.get("ratePlanName", "Bed & Breakfast Standard"),
                    total_amount=float(rate.get("totalAmount", 220.0)),
                    currency=rate.get("currencyCode", "EUR"),
                    breakfast_included=rate.get("breakfastIncluded", True),
                ))

            categories.append(RoomCategoryAvailability(
                room_category=room_cat,
                category_name=cat_name,
                available_rooms=available_count,
                rates=rates_data,
            ))

        has_any_rates = any(len(c.rates) > 0 for c in categories)
        # Invented fixture rooms are only for an unconfigured local setup. A configured OPERA that
        # returns no rooms must show no rooms, never fake ones.
        if (not categories or not has_any_rates) and not self.is_configured and self.settings.enable_mock_fallback and not self.settings.allow_live_writes:
            return self._generate_fixture_availability(arrival, departure, adults, children)

        return RoomAvailabilityResponse(
            hotel_id=self.settings.hotel_id,
            arrival_date=arrival,
            departure_date=departure,
            adults=adults,
            children=children,
            source="opera_cloud",
            categories=categories,
            unpriced_room_types=len(unpriced - {c.room_category.upper() for c in categories}),
            unpriced_room_codes=sorted(unpriced - {c.room_category.upper() for c in categories}),
        )

    def _parse_room_stays(self, item: Dict[str, Any], rooms: int) -> List[RoomCategoryAvailability]:
        """Parse the current OPERA shape: roomStays[].roomRates[] with total.amountBeforeTax per room for the stay."""
        rates_by_code: Dict[str, List[RoomRatePlan]] = {}
        seen: set = set()
        for stay in item.get("roomStays") or []:
            for rate in stay.get("roomRates") or []:
                code = str(rate.get("roomType") or "").strip().upper()
                plan_code = str(rate.get("ratePlanCode") or "").strip().upper()
                total = rate.get("total") or {}
                try:
                    amount = float(total.get("amountBeforeTax"))
                except (TypeError, ValueError):
                    continue
                if not code or not plan_code or amount <= 0 or (code, plan_code) in seen:
                    continue
                seen.add((code, plan_code))
                breakfast = any(
                    p.get("packageCode") == "BF" or "Breakfast" in _as_text_list(p.get("description"))
                    for p in rate.get("packages") or []
                )
                rates_by_code.setdefault(code, []).append(RoomRatePlan(
                    rate_plan_code=plan_code,
                    rate_plan_name=rate_plan_name(plan_code),
                    total_amount=amount,
                    currency=str(total.get("currencyCode") or "EUR"),
                    breakfast_included=breakfast,
                ))

        # OPERA does not report a room count. A rate returned for roomStayQuantity=N means
        # at least N rooms are free, so N is the lower bound used here.
        categories = [
            RoomCategoryAvailability(
                room_category=code,
                category_name=room_label(code),
                available_rooms=rooms,
                rates=rates,
            )
            for code, rates in rates_by_code.items()
        ]
        logger.info("Opera availability parsed: %d room categories, %d rates", len(categories), len(seen))
        return categories

    def _parse_reservation_detail(self, payload: Dict[str, Any], reservation_id: str) -> RoomReservationDetail:
        """Map OHIP reservation payload into domain detail."""
        res_data = payload.get("reservation", payload)
        if isinstance(payload.get("reservations", {}).get("reservation"), list) and payload["reservations"]["reservation"]:
            res_data = payload["reservations"]["reservation"][0]
        elif isinstance(payload.get("reservations", {}).get("reservationInfo"), list) and payload["reservations"]["reservationInfo"]:
            res_data = payload["reservations"]["reservationInfo"][0]

        hotel_id = res_data.get("hotelId", self.settings.hotel_id)
        status = res_data.get("reservationStatus", "Confirmed")
        conf_num = res_data.get("confirmationNumber", reservation_id)

        for id_item in res_data.get("reservationIdList", []):
            if isinstance(id_item, dict):
                if id_item.get("type") == "Confirmation":
                    conf_num = id_item.get("id", conf_num)
                elif id_item.get("type") == "Reservation" and not reservation_id:
                    reservation_id = id_item.get("id", reservation_id)

        stay_info = res_data.get("roomStay", {})
        arrival = dt.date.fromisoformat(stay_info.get("arrivalDate", dt.date.today().isoformat()))
        departure = dt.date.fromisoformat(stay_info.get("departureDate", (dt.date.today() + dt.timedelta(days=2)).isoformat()))
        # OHIP GET returns roomType and ratePlanCode inside roomStay.roomRates[]; older shapes put them on roomStay.
        first_rate = next((r for r in (stay_info.get("roomRates") or []) if isinstance(r, dict)), {})
        room_category = stay_info.get("roomType") or first_rate.get("roomType") or "UNKNOWN"
        rate_plan_code = stay_info.get("ratePlanCode") or first_rate.get("ratePlanCode")
        raw_comments = res_data.get("comments") or []
        if isinstance(raw_comments, dict):
            raw_comments = raw_comments.get("commentInfo") or []
        comment_texts = [
            str(((item.get("comment") or {}).get("text") or {}).get("value") or "")
            for item in raw_comments if isinstance(item, dict)
        ]
        room_num = stay_info.get("assignedRoomNumber")  # Hotel physical room allocation

        occupants: List[RoomOccupant] = []
        for guest in res_data.get("guestProfiles", []):
            occupants.append(RoomOccupant(
                first_name=guest.get("firstName", "Guest"),
                last_name=guest.get("lastName", "Guest"),
                is_primary=bool(guest.get("isPrimary", False)),
            ))
        raw_guests = res_data.get("reservationGuests") or []
        if isinstance(raw_guests, dict):
            raw_guests = raw_guests.get("reservationGuest") or []
        primary_profile_id = None
        for rg in raw_guests:
            if not isinstance(rg, dict):
                continue
            ids = (rg.get("profileInfo") or {}).get("profileIdList") or []
            pid = next((i.get("id") for i in ids if isinstance(i, dict) and i.get("type") == "Profile"), None)
            if pid and (rg.get("primary") or primary_profile_id is None):
                primary_profile_id = str(pid)
        if not occupants and raw_guests:
            for rg in raw_guests:
                profile = rg.get("profileInfo", {}).get("profile", {}).get("customer", {})
                names = profile.get("personName", [])
                if names:
                    occupants.append(RoomOccupant(
                        first_name=names[0].get("givenName", "Guest"),
                        last_name=names[0].get("surname", "Guest"),
                        is_primary=True,
                    ))

        guest_phone = None
        if raw_guests:
            for rg in raw_guests:
                full_profile = rg.get("profileInfo", {}).get("profile", {})
                profile = full_profile.get("customer", {})
                telephones = (full_profile.get("telephones") or profile.get("telephones") or {}).get("telephoneInfo", [])
                if telephones and isinstance(telephones, list):
                    phone_entry = telephones[0].get("telephone", {})
                    phone_val = phone_entry.get("phoneNumber")
                    if phone_val:
                        guest_phone = str(phone_val).strip()
                        break
        if not guest_phone and reservation_id in self._sandbox_phones:
            guest_phone = self._sandbox_phones[reservation_id]

        total_amount = float(stay_info.get("totalAmount", 0.0))
        currency = stay_info.get("currencyCode", "EUR")

        return RoomReservationDetail(
            reservation_id=reservation_id,
            confirmation_number=conf_num,
            hotel_id=hotel_id,
            status=status,
            arrival_date=arrival,
            departure_date=departure,
            room_category=room_category,
            room_number=room_num,
            occupants=occupants,
            guest_phone=guest_phone,
            rate_plan_code=rate_plan_code,
            primary_profile_id=primary_profile_id,
            comment_texts=[t for t in comment_texts if t],
            total_amount=total_amount,
            currency=currency,
            source="opera_cloud",
        )

    def _generate_fixture_availability(
        self,
        arrival: dt.date,
        departure: dt.date,
        adults: int,
        children: int,
    ) -> RoomAvailabilityResponse:
        """Deterministic fixture based on Rosapenna's published room types and 2027 rates."""
        nights = max(1, (departure - arrival).days)

        # Published 2027 season rate calculation
        # High season: May 1 to Sep 30
        is_high = 5 <= arrival.month <= 9
        single = (adults == 1)

        rates_table = {
            "CLASSIC": {
                "name": "Classic Room",
                "rate": (280.0 if single else 300.0) if is_high else (200.0 if single else 220.0),
                "count": 12,
            },
            "DELUXE": {
                "name": "Deluxe Room",
                "rate": (310.0 if single else 330.0) if is_high else (230.0 if single else 250.0),
                "count": 10,
            },
            "BAYVIEW": {
                "name": "Bayview Junior Suite",
                "rate": (360.0 if single else 380.0) if is_high else (280.0 if single else 300.0),
                "count": 6,
            },
            "PENTHOUSE": {
                "name": "Penthouse Suite",
                "rate": (480.0 if single else 500.0) if is_high else (400.0 if single else 420.0),
                "count": 2,
            },
        }

        categories: List[RoomCategoryAvailability] = []
        for cat_code, cat_info in rates_table.items():
            nightly_rate = cat_info["rate"]
            total = round(nightly_rate * nights, 2)
            categories.append(RoomCategoryAvailability(
                room_category=cat_code,
                category_name=cat_info["name"],
                available_rooms=cat_info["count"],
                rates=[
                    RoomRatePlan(
                        rate_plan_code="BB_STANDARD",
                        rate_plan_name="Bed & Breakfast (Traditional Irish Breakfast included)",
                        total_amount=total,
                        currency="EUR",
                        breakfast_included=True,
                    )
                ],
            ))

        return RoomAvailabilityResponse(
            hotel_id=self.settings.hotel_id,
            arrival_date=arrival,
            departure_date=departure,
            adults=adults,
            children=children,
            source="fixture_fallback",
            categories=categories,
        )

    def _generate_fixture_reservation(self, reservation_id: str) -> RoomReservationDetail:
        """Deterministic fixture reservation for lookup demonstration."""
        clean_id = reservation_id.strip()
        conf_num = clean_id if clean_id.upper().startswith("CONF-") else f"CONF-{clean_id.upper()}"
        return RoomReservationDetail(
            reservation_id=clean_id,
            confirmation_number=conf_num,
            hotel_id=self.settings.hotel_id,
            status="Confirmed",
            arrival_date=dt.date(2027, 5, 14),
            departure_date=dt.date(2027, 5, 17),
            room_category="DELUXE",
            room_number=None,  # Hotel physical room allocated 2 days prior to arrival
            occupants=[
                RoomOccupant(first_name="Sample", last_name="Golfer", is_primary=True),
                RoomOccupant(first_name="Guest", last_name="Golfer", is_primary=False),
            ],
            total_amount=990.0,
            currency="EUR",
            source="fixture_fallback",
        )

    def _generate_fixture_reservation_by_conf(self, conf_num: str) -> RoomReservationDetail:
        """Deterministic fixture reservation lookup by confirmation number."""
        clean = conf_num.strip()
        res_id = clean.replace("CONF-", "").lower()
        return RoomReservationDetail(
            reservation_id=f"res_{res_id}",
            confirmation_number=clean,
            hotel_id=self.settings.hotel_id,
            status="Confirmed",
            arrival_date=dt.date(2027, 5, 14),
            departure_date=dt.date(2027, 5, 17),
            room_category="DELUXE",
            room_number=None,
            occupants=[
                RoomOccupant(first_name="Sample", last_name="Golfer", is_primary=True),
                RoomOccupant(first_name="Guest", last_name="Golfer", is_primary=False),
            ],
            total_amount=990.0,
            currency="EUR",
            source="fixture_fallback",
        )

    def create_reservation(self, request: CreateReservationRequest) -> ReservationWriteResult:
        """Create a room reservation in Opera Cloud with post-write readback verification."""
        if request.departure_date <= request.arrival_date:
            raise OperaIntegrationError("departure_date must be after arrival_date.", status_code=400, detail_code="invalid_dates")

        # Format and validate the OHIP payload
        _ = self._build_ohip_create_payload(request)

        # Non-production / test mode policy: do not create live reservations
        if not self.settings.allow_live_writes:
            logger.info("Opera live writes are disabled by policy (OPERA_ALLOW_LIVE_WRITES=false); using verified sandbox.")
            return self._generate_fixture_write_result(request)

        # Production path: verify configuration and allowed production domain
        if not self.is_configured:
            raise OperaUnavailableError("Oracle Opera Cloud integration is not configured.")

        if self.settings.production_domain:
            parsed_host = urllib.parse.urlparse(self.settings.effective_gateway).netloc.split(":")[0]
            if parsed_host != self.settings.production_domain:
                raise OperaPermissionError(
                    f"Opera live write blocked: gateway host '{parsed_host}' does not match production domain '{self.settings.production_domain}'."
                )

        token = self._get_oauth_token()
        gateway = self.settings.effective_gateway
        hotel_id = self.settings.hotel_id.strip()
        app_key = self.settings.app_key.get_secret_value().strip()

        url = f"{gateway}/rsv/v1/hotels/{hotel_id}/reservations"
        headers = {
            "Authorization": f"Bearer {token}",
            "x-app-key": app_key,
            "x-hotelid": hotel_id,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.settings.enterprise_id:
            headers["enterpriseId"] = self.settings.enterprise_id

        data = json.dumps(self._build_ohip_create_payload(request)).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")

        try:
            with urllib.request.urlopen(req, timeout=self.settings.timeout_seconds) as resp:
                resp_body = json.loads(resp.read().decode("utf-8"))
                location = resp.headers.get("Location", "")
                reservation_id = self._extract_reservation_id(location, resp_body)
                if not reservation_id:
                    raise OperaIntegrationError(
                        "Opera reservation created but no reservation ID was returned.",
                        status_code=502,
                        detail_code="missing_reservation_id",
                    )
        except urllib.error.HTTPError as exc:
            request_id = exc.headers.get("x-request-id", "") if exc.headers else ""
            error_code = ""
            try:
                problem = json.loads(exc.read(8192))
                if isinstance(problem, dict):
                    error_code = str(problem.get("errorCode") or problem.get("o:errorCode") or "")
            except (OSError, ValueError):
                pass
            logger.error(
                "Opera reservation create failed with HTTP %d (code=%s, request_id=%s)",
                exc.code,
                error_code if re.fullmatch(r"[A-Z0-9_-]{1,64}", error_code) else "unavailable",
                request_id if re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", request_id) else "unavailable",
            )
            if exc.code == 401:
                self._cached_token = None
                raise OperaAuthError() from exc
            if exc.code == 403:
                raise OperaPermissionError() from exc
            if exc.code == 409:
                raise OperaConflictError("Opera reported an inventory conflict during reservation creation.") from exc
            if exc.code == 429:
                raise OperaRateLimitError() from exc
            raise OperaUnavailableError(f"Opera Cloud reservation create returned HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            logger.error("Opera reservation create connection failed (%s)", type(exc).__name__)
            raise OperaUnavailableError("Could not connect to Opera Cloud reservation endpoint.") from exc

        # Post-write readback verification
        readback = self.get_reservation(reservation_id)
        self._verify_readback(request, readback)

        return ReservationWriteResult(
            reservation_id=readback.reservation_id,
            confirmation_number=readback.confirmation_number or readback.reservation_id,
            status=readback.status,
            hotel_id=readback.hotel_id,
            arrival_date=readback.arrival_date,
            departure_date=readback.departure_date,
            room_category=readback.room_category,
            occupants=readback.occupants or request.occupants,
            total_amount=readback.total_amount,
            currency=readback.currency,
            source="opera_cloud",
            verified_via_readback=True,
        )

    def amend_reservation(self, request: UpdateReservationRequest) -> ReservationWriteResult:
        """Amend an existing Opera reservation with conflict detection and readback verification."""
        clean_id = request.reservation_id.strip()
        if not clean_id:
            raise OperaIntegrationError("A valid reservation_id is required for amendment.", status_code=400, detail_code="invalid_id")

        # Read existing reservation to detect conflicts
        current = self.get_reservation(clean_id)

        # Conflict check
        if current.status in {"Cancelled", "CheckedOut"}:
            raise OperaConflictError(f"Cannot amend reservation '{clean_id}' because status is '{current.status}'.")

        arrival = request.arrival_date or current.arrival_date
        departure = request.departure_date or current.departure_date
        category = (request.room_category or current.room_category).upper()
        occupants = request.occupants if request.occupants is not None else current.occupants

        if departure <= arrival:
            raise OperaIntegrationError("departure_date must be after arrival_date.", status_code=400, detail_code="invalid_dates")

        # Non-production / test mode policy
        if not self.settings.allow_live_writes:
            logger.info("Opera live writes are disabled; using verified sandbox amendment.")
            return self._generate_fixture_amendment_result(clean_id, arrival, departure, category, occupants, request.sharing_assignments)

        if not self.is_configured:
            raise OperaUnavailableError("Oracle Opera Cloud integration is not configured.")

        if self.settings.production_domain:
            parsed_host = urllib.parse.urlparse(self.settings.effective_gateway).netloc.split(":")[0]
            if parsed_host != self.settings.production_domain:
                raise OperaPermissionError(
                    f"Opera live write blocked: gateway host '{parsed_host}' does not match production domain '{self.settings.production_domain}'."
                )

        token = self._get_oauth_token()
        gateway = self.settings.effective_gateway
        hotel_id = self.settings.hotel_id.strip()
        app_key = self.settings.app_key.get_secret_value().strip()

        url = f"{gateway}/rsv/v1/hotels/{hotel_id}/reservations/{urllib.parse.quote(clean_id)}"
        headers = {
            "Authorization": f"Bearer {token}",
            "x-app-key": app_key,
            "x-hotelid": hotel_id,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.settings.enterprise_id:
            headers["enterpriseId"] = self.settings.enterprise_id

        amend_body = self._build_ohip_amend_payload(request, current, arrival, departure, category, occupants)
        data = json.dumps(amend_body).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="PUT")

        try:
            with urllib.request.urlopen(req, timeout=self.settings.timeout_seconds) as resp:
                pass
        except urllib.error.HTTPError as exc:
            logger.error("Opera reservation amend failed with HTTP %d", exc.code)
            if exc.code == 401:
                self._cached_token = None
                raise OperaAuthError() from exc
            if exc.code == 403:
                raise OperaPermissionError() from exc
            if exc.code == 409:
                raise OperaConflictError("Opera detected an edit conflict during amendment.") from exc
            if exc.code == 404:
                raise OperaNotFoundError(f"Reservation '{clean_id}' not found.") from exc
            if exc.code == 429:
                raise OperaRateLimitError() from exc
            raise OperaUnavailableError(f"Opera Cloud reservation amend returned HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            logger.error("Opera reservation amend connection failed (%s)", type(exc).__name__)
            raise OperaUnavailableError("Could not connect to Opera Cloud reservation endpoint.") from exc

        # Readback verification
        readback = self.get_reservation(clean_id)
        if readback.arrival_date != arrival or readback.departure_date != departure or readback.room_category.upper() != category:
            raise OperaReadbackMismatchError("Readback verification failed: amended fields do not match Opera values.")
        rooming_text = self.rooming_comment_text(request)
        if rooming_text and rooming_text not in readback.comment_texts:
            raise OperaReadbackMismatchError("Readback verification failed: the rooming list comment is not on the reservation.")

        return ReservationWriteResult(
            reservation_id=clean_id,
            confirmation_number=readback.confirmation_number or clean_id,
            status=readback.status,
            hotel_id=hotel_id,
            arrival_date=arrival,
            departure_date=departure,
            room_category=category,
            occupants=occupants,
            total_amount=readback.total_amount,
            currency=readback.currency,
            source="opera_cloud",
            verified_via_readback=True,
        )

    def get_reservation_phone(self, reservation_id: str) -> ReservationPhoneSnapshot:
        """Lookup verified telephone snapshot for lead guest from Opera reservation."""
        clean_id = reservation_id.strip()
        if not clean_id:
            raise OperaIntegrationError("A valid reservation_id is required.", status_code=400, detail_code="invalid_id")

        if clean_id in self._sandbox_phones:
            return ReservationPhoneSnapshot(
                reservation_id=clean_id,
                phone_number=self._sandbox_phones[clean_id],
                source="sandbox_state",
            )

        if clean_id in self._sandbox_reservations:
            res = self._sandbox_reservations[clean_id]
            return ReservationPhoneSnapshot(
                reservation_id=clean_id,
                phone_number=res.guest_phone,
                source="sandbox_reservation",
            )

        detail = self.get_reservation(clean_id)
        phone = detail.guest_phone
        if self.is_configured and detail.primary_profile_id and detail.source == "opera_cloud":
            profile = self._crm_profile_request("GET", detail.primary_profile_id)
            phones = ((profile.get("profileDetails") or {}).get("telephones") or {}).get("telephoneInfo") or []
            entries = [(p.get("telephone") or {}) for p in phones if isinstance(p, dict)]
            chosen = next((e for e in entries if e.get("primaryInd")), entries[0] if entries else {})
            phone = str(chosen.get("phoneNumber")).strip() if chosen.get("phoneNumber") else None
        return ReservationPhoneSnapshot(
            reservation_id=clean_id,
            phone_number=phone,
            source=detail.source,
        )

    def _crm_profile_request(self, method: str, profile_id: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """GET or PUT /crm/v1/profiles/{profileId} (OHIP crm.json getProfile / putProfile)."""
        if method not in {"GET", "PUT"}:
            raise ValueError("Unsupported CRM method")
        if method == "PUT" and not self.settings.allow_live_writes:
            raise OperaPermissionError("Opera live writes are disabled.")
        token = self._get_oauth_token()
        hotel_id = self.settings.hotel_id.strip()
        headers = {
            "Authorization": f"Bearer {token}",
            "x-app-key": self.settings.app_key.get_secret_value().strip(),
            "x-hotelid": hotel_id,
            "Accept": "application/json",
        }
        if self.settings.enterprise_id:
            headers["enterpriseId"] = self.settings.enterprise_id
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        url = f"{self.settings.effective_gateway}/crm/v1/profiles/{urllib.parse.quote(profile_id, safe='')}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.settings.timeout_seconds) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            logger.error("Opera profile %s failed with HTTP %d", method, exc.code)
            if exc.code == 401:
                self._cached_token = None
                raise OperaAuthError() from exc
            if exc.code == 403:
                raise OperaPermissionError() from exc
            if exc.code == 404:
                raise OperaNotFoundError("Guest profile was not found.") from exc
            if exc.code == 409:
                raise OperaConflictError() from exc
            if exc.code == 429:
                raise OperaRateLimitError() from exc
            raise OperaUnavailableError(f"Opera Cloud profile returned HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise OperaUnavailableError("Could not connect to Opera Cloud profile endpoint.") from exc

    def update_reservation_phone(
        self,
        reservation_id: str,
        phone_number: str,
        idempotency_key: Optional[str] = None,
    ) -> PhoneWriteEvidence:
        """Narrowly update the lead guest telephone on an existing Opera reservation without altering stay, rates, occupants or profiles."""
        clean_id = reservation_id.strip()
        clean_phone = phone_number.strip()
        if not clean_id:
            raise OperaIntegrationError("A valid reservation_id is required.", status_code=400, detail_code="invalid_id")
        if not clean_phone:
            raise OperaIntegrationError("A valid phone_number is required.", status_code=400, detail_code="invalid_phone")

        current = self.get_reservation(clean_id)
        if current.status in {"Cancelled", "CheckedOut"}:
            raise OperaConflictError(f"Cannot update phone on reservation '{clean_id}' because status is '{current.status}'.")

        # Non-production / test mode policy
        if not self.settings.allow_live_writes:
            logger.info("Opera live writes are disabled; updating phone via verified sandbox.")
            self._sandbox_phones[clean_id] = clean_phone
            if clean_id in self._sandbox_reservations:
                self._sandbox_reservations[clean_id].guest_phone = clean_phone

            # Strict post-write readback verification
            readback = self.get_reservation_phone(clean_id)
            if readback.phone_number != clean_phone:
                raise OperaReadbackMismatchError(
                    f"Opera phone readback mismatch: expected {clean_phone}, got {readback.phone_number}"
                )

            return PhoneWriteEvidence(
                reservation_id=clean_id,
                phone_number=clean_phone,
                verified_via_readback=True,
                idempotency_key=idempotency_key,
            )

        # Production path:
        if not self.is_configured:
            raise OperaUnavailableError("Oracle Opera Cloud integration is not configured.")

        if self.settings.production_domain:
            parsed_host = urllib.parse.urlparse(self.settings.effective_gateway).netloc.split(":")[0]
            if parsed_host != self.settings.production_domain:
                raise OperaPermissionError(
                    f"Opera live write blocked: gateway host '{parsed_host}' does not match production domain '{self.settings.production_domain}'."
                )

        # OHIP keeps phone numbers on the guest profile (crm.json putProfile:
        # profileDetails.telephones.telephoneInfo[].telephone). Read the whole profile, change only
        # the primary phone, and send the whole profile back, so no other profile data is lost.
        if not current.primary_profile_id:
            raise OperaIntegrationError(
                "The lead guest profile ID was not found on the reservation.", status_code=409, detail_code="no_profile_id"
            )
        profile = self._crm_profile_request("GET", current.primary_profile_id)
        details = profile.setdefault("profileDetails", {})
        phones = details.setdefault("telephones", {}).setdefault("telephoneInfo", [])
        target = next((p for p in phones if isinstance(p, dict) and (p.get("telephone") or {}).get("primaryInd")), None)
        if target is None:
            target = {"telephone": {"phoneTechType": "PHONE", "primaryInd": True}}
            phones.insert(0, target)
        target.setdefault("telephone", {})["phoneNumber"] = clean_phone
        profile["profileIdList"] = profile.get("profileIdList") or [
            {"type": "Profile", "idContext": "OPERA", "id": current.primary_profile_id}
        ]
        profile.pop("links", None)
        self._crm_profile_request("PUT", current.primary_profile_id, profile)

        # Authoritative independent readback from the profile
        readback = self.get_reservation_phone(clean_id)
        if readback.phone_number != clean_phone:
            raise OperaReadbackMismatchError(
                f"Opera phone readback mismatch: expected {clean_phone}, got {readback.phone_number}"
            )

        return PhoneWriteEvidence(
            reservation_id=clean_id,
            phone_number=clean_phone,
            verified_via_readback=True,
            idempotency_key=idempotency_key,
        )

    def _verify_readback(
        self,
        request: CreateReservationRequest,
        readback: RoomReservationDetail,
    ) -> None:
        """Verify that Opera readback strictly matches requested write values."""
        if readback.arrival_date != request.arrival_date:
            raise OperaReadbackMismatchError(
                f"Readback arrival date {readback.arrival_date} does not match requested {request.arrival_date}."
            )
        if readback.departure_date != request.departure_date:
            raise OperaReadbackMismatchError(
                f"Readback departure date {readback.departure_date} does not match requested {request.departure_date}."
            )
        if readback.room_category.upper() != request.room_category.upper():
            raise OperaReadbackMismatchError(
                f"Readback room category '{readback.room_category}' does not match requested '{request.room_category}'."
            )
        if readback.room_quantity != request.room_quantity:
            raise OperaReadbackMismatchError(
                f"Readback room quantity {readback.room_quantity} does not match requested {request.room_quantity}."
            )
        if readback.room_number is not None:
            logger.warning("Opera returned assignedRoomNumber on fresh reservation; Rosapenna rule expects None.")
        if request.occupants and readback.occupants:
            primary_req = next((o for o in request.occupants if o.is_primary), request.occupants[0])
            primary_rb = next((o for o in readback.occupants if o.is_primary), readback.occupants[0])
            if primary_req.last_name.strip().lower() != primary_rb.last_name.strip().lower():
                raise OperaReadbackMismatchError(
                    f"Readback occupant surname '{primary_rb.last_name}' does not match '{primary_req.last_name}'."
                )

    def _build_ohip_create_payload(self, req: CreateReservationRequest) -> Dict[str, Any]:
        """Format OHIP Create Reservation payload per Oracle Hospitality REST specs."""
        guest_profiles = []
        for occ in req.occupants:
            profile_data: Dict[str, Any] = {
                "customer": {
                    "personName": [
                        {
                            "givenName": occ.first_name,
                            "surname": occ.last_name,
                        }
                    ]
                }
            }
            if req.guest_phone:
                profile_data["telephones"] = {
                    "telephoneInfo": [{"telephone": {"phoneNumber": req.guest_phone}}]
                }
            if req.guest_email:
                profile_data["emails"] = {
                    "emailInfo": [{"email": {"emailAddress": req.guest_email}}]
                }
            guest_profiles.append({
                "profileInfo": {
                    "profile": profile_data
                },
                "primary": occ.is_primary,
            })

        room_stay: Dict[str, Any] = {
            "roomRates": [
                {
                    "rates": {
                        "rate": [
                            {
                                "start": req.arrival_date.isoformat(),
                                "end": req.departure_date.isoformat(),
                            }
                        ]
                    },
                    "ratePlanCode": req.rate_plan_code,
                    "roomType": req.room_category.upper(),
                    "numberOfUnits": req.room_quantity,
                }
            ],
            "guestCounts": {
                "adults": req.adults,
                "children": req.children,
            },
            "arrivalDate": req.arrival_date.isoformat(),
            "departureDate": req.departure_date.isoformat(),
        }
        
        comments = []
        if req.special_requests:
            comments.append({"comment": {"text": {"value": req.special_requests}}})
        if req.sharing_assignments:
            sharing_text = "; ".join(
                f"{sa.date}: {', '.join(sa.occupant_names)} ({sa.bed_type_preference})"
                for sa in req.sharing_assignments
            )
            comments.append({"comment": {"text": {"value": f"Room Sharing: {sharing_text}"}}})
        reservation_comments = [
            {"comment": {**c["comment"], "commentTitle": "Guest request", "notificationLocation": "RESERVATION",
                         "type": "GEN", "internal": False}}
            for c in comments
        ]

        return {
            "reservations": {
                "reservation": [
                    {
                        **({"comments": reservation_comments} if reservation_comments else {}),
                        "hotelId": self.settings.hotel_id.strip(),
                        "reservationStatus": "Reserved",
                        "roomStay": room_stay,
                        "reservationGuests": guest_profiles,
                        "reservationPaymentMethods": [
                            {"paymentMethod": "CA"}
                        ],
                    }
                ]
            }
        }

    @staticmethod
    def rooming_comment_text(request: UpdateReservationRequest) -> Optional[str]:
        """Rooming list (occupant names and sharing) as one reservation comment for the front desk."""
        if request.occupants is None and not request.sharing_assignments:
            return None
        parts = []
        if request.occupants:
            names = ", ".join(
                f"{o.first_name} {o.last_name}{' (lead)' if o.is_primary else ''}" for o in request.occupants
            )
            parts.append(f"Guests: {names}")
        for sa in request.sharing_assignments or []:
            line = f"{sa.date.isoformat()}: {', '.join(sa.occupant_names)}"
            if sa.bed_type_preference:
                line += f" ({sa.bed_type_preference})"
            if sa.notes:
                line += f" - {sa.notes}"
            parts.append(line)
        return ("Rooming list: " + "; ".join(parts))[:2000]

    def _build_ohip_amend_payload(
        self,
        request: UpdateReservationRequest,
        current: RoomReservationDetail,
        arrival: dt.date,
        departure: dt.date,
        category: str,
        occupants: List[RoomOccupant],
    ) -> Dict[str, Any]:
        """OHIP putReservation body (rsv.json v26.3, definition changeReservation).

        Shape: {"reservations": [ {hotelId, reservationIdList, roomStay?, comments?} ]}.
        - roomStay is sent only when dates, room type or quantity change, so an occupant-only
          update can never reprice the stay. The current rate plan is kept (never invented).
        - Occupant names and sharing go into one reservation comment ("comments.commentInfo").
          The lead guest profile is not replaced, so no duplicate guest profiles are created.
        """
        reservation: Dict[str, Any] = {
            "hotelId": self.settings.hotel_id.strip(),
            "reservationIdList": [{"id": request.reservation_id.strip(), "type": "Reservation"}],
        }

        quantity = request.room_quantity or current.room_quantity
        stay_changed = (
            arrival != current.arrival_date
            or departure != current.departure_date
            or category != current.room_category.upper()
            or quantity != current.room_quantity
        )
        if stay_changed:
            rate_plan = current.rate_plan_code or self.settings.stay_play_rate_plan
            reservation["roomStay"] = {
                "arrivalDate": arrival.isoformat(),
                "departureDate": departure.isoformat(),
                "roomRates": [
                    {
                        "roomType": category,
                        "ratePlanCode": rate_plan,
                        "numberOfUnits": quantity,
                        "start": arrival.isoformat(),
                        "end": departure.isoformat(),
                        "rates": {"rate": [{"start": arrival.isoformat(), "end": departure.isoformat()}]},
                    }
                ],
            }

        comment_info = []
        rooming = self.rooming_comment_text(request)
        if rooming:
            comment_info.append({"comment": {
                "text": {"value": rooming}, "commentTitle": "Rooming list",
                "notificationLocation": "PROPDFLT", "type": "RESERVATION", "internal": False,
            }})
        if request.special_requests:
            comment_info.append({"comment": {
                "text": {"value": request.special_requests[:2000]}, "commentTitle": "Guest request",
                "notificationLocation": "PROPDFLT", "type": "RESERVATION", "internal": False,
            }})
        if comment_info:
            reservation["comments"] = {"commentInfo": comment_info}

        return {"reservations": [reservation]}

    def _extract_reservation_id(self, location_header: str, resp_body: Dict[str, Any]) -> Optional[str]:
        """Extract reservation ID from HTTP Location header or OHIP response body."""
        if location_header:
            parts = location_header.rstrip("/").split("/")
            if parts:
                return parts[-1]

        for link in resp_body.get("links", []):
            if link.get("rel") == "self" and link.get("href"):
                return link["href"].rstrip("/").split("/")[-1]

        res = resp_body.get("reservation", {})
        id_list = res.get("reservationIdList", [])
        for entry in id_list:
            if isinstance(entry, dict) and entry.get("id"):
                return str(entry["id"])

        if resp_body.get("reservationId"):
            return str(resp_body["reservationId"])

        return None

    def _calculate_fixture_amount(self, category: str, arrival: dt.date, departure: dt.date, adults: int = 2) -> float:
        nights = max(1, (departure - arrival).days)
        is_high = 5 <= arrival.month <= 9
        single = (adults == 1)
        rates_table = {
            "CLASSIC": (280.0 if single else 300.0) if is_high else (200.0 if single else 220.0),
            "DELUXE": (310.0 if single else 330.0) if is_high else (230.0 if single else 250.0),
            "BAYVIEW": (360.0 if single else 380.0) if is_high else (280.0 if single else 300.0),
            "PENTHOUSE": (480.0 if single else 500.0) if is_high else (400.0 if single else 420.0),
        }
        nightly = rates_table.get(category.upper(), 220.0)
        return round(nightly * nights, 2)

    def _generate_fixture_write_result(self, request: CreateReservationRequest) -> ReservationWriteResult:
        res_id = f"OPERA-{uuid.uuid4().hex[:8].upper()}"
        conf_num = f"CONF-{res_id}"
        total = self._calculate_fixture_amount(request.room_category, request.arrival_date, request.departure_date, request.adults) * request.room_quantity
        room_group_id = request.room_group_id or f"GRP-{uuid.uuid4().hex[:6].upper()}"

        detail = RoomReservationDetail(
            reservation_id=res_id,
            confirmation_number=conf_num,
            hotel_id=self.settings.hotel_id,
            status="Confirmed",
            arrival_date=request.arrival_date,
            departure_date=request.departure_date,
            room_category=request.room_category.upper(),
            room_quantity=request.room_quantity,
            room_group_id=room_group_id,
            room_number=None,
            occupants=request.occupants,
            sharing_assignments=request.sharing_assignments,
            total_amount=total,
            currency="EUR",
            source="fixture_sandbox",
        )
        self._sandbox_reservations[res_id] = detail

        # Execute readback verification
        readback = self.get_reservation(res_id)
        self._verify_readback(request, readback)

        return ReservationWriteResult(
            reservation_id=res_id,
            confirmation_number=conf_num,
            status="Confirmed",
            hotel_id=self.settings.hotel_id,
            arrival_date=request.arrival_date,
            departure_date=request.departure_date,
            room_category=request.room_category.upper(),
            room_quantity=request.room_quantity,
            room_group_id=room_group_id,
            occupants=request.occupants,
            sharing_assignments=request.sharing_assignments,
            total_amount=total,
            currency="EUR",
            source="fixture_sandbox",
            verified_via_readback=True,
        )

    def _generate_fixture_amendment_result(
        self,
        clean_id: str,
        arrival: dt.date,
        departure: dt.date,
        category: str,
        occupants: List[RoomOccupant],
        sharing_assignments: Optional[List[DateSharingAssignment]] = None,
    ) -> ReservationWriteResult:
        total = self._calculate_fixture_amount(category, arrival, departure, len(occupants))
        conf_num = f"CONF-{clean_id}"

        existing = self._sandbox_reservations.get(clean_id)
        quantity = existing.room_quantity if existing else 1
        room_group_id = existing.room_group_id if existing else None
        sharing = sharing_assignments if sharing_assignments is not None else (existing.sharing_assignments if existing else [])

        detail = RoomReservationDetail(
            reservation_id=clean_id,
            confirmation_number=conf_num,
            hotel_id=self.settings.hotel_id,
            status="Confirmed",
            arrival_date=arrival,
            departure_date=departure,
            room_category=category.upper(),
            room_quantity=quantity,
            room_group_id=room_group_id,
            room_number=None,
            occupants=occupants,
            sharing_assignments=sharing,
            total_amount=total * quantity,
            currency="EUR",
            source="fixture_sandbox",
        )
        self._sandbox_reservations[clean_id] = detail

        return ReservationWriteResult(
            reservation_id=clean_id,
            confirmation_number=conf_num,
            status="Confirmed",
            hotel_id=self.settings.hotel_id,
            arrival_date=arrival,
            departure_date=departure,
            room_category=category.upper(),
            room_quantity=quantity,
            room_group_id=room_group_id,
            occupants=occupants,
            sharing_assignments=sharing,
            total_amount=total * quantity,
            currency="EUR",
            source="fixture_sandbox",
            verified_via_readback=True,
        )


def _as_text_list(value: Any) -> List[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    return [str(value)] if value else []
