package com.example.pick_dream.ui.home.reservation

import com.example.pick_dream.model.Reservation
import com.example.pick_dream.repository.RepositoryErrorKind
import com.example.pick_dream.repository.RepositoryFailure
import com.example.pick_dream.repository.RepositoryResult
import com.example.pick_dream.repository.awaitWithTimeout
import com.google.firebase.functions.FirebaseFunctionsException
import com.google.firebase.functions.ktx.functions
import com.google.firebase.ktx.Firebase
import java.util.UUID

/**
 * Client contract for the server-authoritative reservation mutation callable.
 *
 * The callable derives the authenticated user's identity.  In particular, create requests
 * deliberately do not send [Reservation.documentId], [Reservation.ownerUid], or
 * [Reservation.userID].
 */
object ReservationCommandClient {
    const val FUNCTION_NAME = "reservation_mutation"

    private const val CREATE_OPERATION = "create"
    private const val CANCEL_OPERATION = "cancel"

    suspend fun createReservation(
        reservation: Reservation,
        requestId: String = UUID.randomUUID().toString()
    ): RepositoryResult<Reservation> = executeReservationCommand("reservation create") {
        Firebase.functions
            .getHttpsCallable(FUNCTION_NAME)
            .call(createReservationPayload(reservation, requestId))
            .awaitWithTimeout()
            .data
    }.let { result ->
        when (result) {
            is RepositoryResult.Success -> reservationCreateResult(result.data)
            is RepositoryResult.Error -> result
        }
    }

    suspend fun cancelReservation(
        reservationId: String,
        requestId: String = UUID.randomUUID().toString()
    ): RepositoryResult<Unit> = executeReservationCommand("reservation cancel") {
        Firebase.functions
            .getHttpsCallable(FUNCTION_NAME)
            .call(cancelReservationPayload(reservationId, requestId))
            .awaitWithTimeout()
            .data
    }.let { result ->
        when (result) {
            is RepositoryResult.Success -> {
                if (cancelledReservationIdFromMutationResponse(result.data) == reservationId) {
                    RepositoryResult.Success(Unit)
                } else {
                    RepositoryResult.Error(
                        RepositoryFailure(RepositoryErrorKind.DATA, "reservation cancel")
                    )
                }
            }

            is RepositoryResult.Error -> result
        }
    }

    private suspend fun executeReservationCommand(
        operation: String,
        command: suspend () -> Any?
    ): RepositoryResult<Any?> = try {
        RepositoryResult.Success(command())
    } catch (throwable: Throwable) {
        RepositoryResult.Error(reservationCommandFailure(operation, throwable))
    }

    internal fun createReservationPayload(
        reservation: Reservation,
        requestId: String
    ): Map<String, Any?> = mapOf(
        "operation" to CREATE_OPERATION,
        "requestId" to requestId,
        "reservation" to mapOf(
            "roomID" to reservation.roomID,
            "eventName" to reservation.eventName,
            "eventDescription" to reservation.eventDescription,
            "eventTarget" to reservation.eventTarget,
            "eventParticipants" to reservation.eventParticipants,
            "startTime" to reservation.startTime,
            "endTime" to reservation.endTime,
            "status" to reservation.status
        )
    )

    internal fun cancelReservationPayload(
        reservationId: String,
        requestId: String
    ): Map<String, Any?> = mapOf(
        "operation" to CANCEL_OPERATION,
        "requestId" to requestId,
        "reservationId" to reservationId
    )
}

internal fun reservationCreateResult(response: Any?): RepositoryResult<Reservation> {
    reservationFromMutationResponse(response)?.let { return RepositoryResult.Success(it) }
    // Only an explicit rejection resolves the request when the receipt is unreadable.
    val rejected = (response as? Map<*, *>)?.get("ok") == false
    val kind = if (rejected) RepositoryErrorKind.DATA else RepositoryErrorKind.UNKNOWN
    return RepositoryResult.Error(RepositoryFailure(kind, "reservation create"))
}

/** Parses either the callable result map or its nested `reservation` map. */
internal fun reservationFromMutationResponse(response: Any?): Reservation? {
    val responseMap = response.asStringKeyedMap() ?: return null
    if ("ok" in responseMap && responseMap["ok"] != true) return null
    if ("operation" in responseMap && responseMap["operation"] != "create") return null
    val reservationMap = responseMap["reservation"].asStringKeyedMap() ?: responseMap
    val documentId = (reservationMap["documentId"] as? String)
        ?: (responseMap["documentId"] as? String)
        ?: return null

    if (documentId.isBlank()) return null

    return Reservation(
        documentId = documentId,
        ownerUid = reservationMap["ownerUid"] as? String ?: "",
        userID = reservationMap["userID"] as? String ?: "",
        roomID = reservationMap["roomID"] as? String ?: "",
        eventName = reservationMap["eventName"] as? String ?: "",
        eventDescription = reservationMap["eventDescription"] as? String ?: "",
        eventTarget = reservationMap["eventTarget"] as? String ?: "",
        eventParticipants = (reservationMap["eventParticipants"] as? Number)?.toInt() ?: 0,
        startTime = reservationMap["startTime"] as? String,
        endTime = reservationMap["endTime"] as? String,
        status = reservationMap["status"] as? String ?: ""
    )
}

internal fun cancelledReservationIdFromMutationResponse(response: Any?): String? =
    response.asStringKeyedMap()?.get("reservationId") as? String

internal fun reservationCommandFailure(
    operation: String,
    throwable: Throwable
): RepositoryFailure {
    val code = (throwable as? FirebaseFunctionsException)?.code?.name
    return RepositoryFailure(
        kind = reservationCommandErrorKind(code),
        operation = operation,
        cause = throwable,
        userMessageOverride = reservationCommandUserMessage(code, throwable.message)
    )
}

internal fun reservationCommandUserMessage(code: String?, serverMessage: String?): String? =
    serverMessage?.takeIf { message ->
        message.isNotBlank() && code in setOf(
            "ALREADY_EXISTS",
            "INVALID_ARGUMENT",
            "FAILED_PRECONDITION",
            "OUT_OF_RANGE",
            "NOT_FOUND",
            "UNAVAILABLE",
            "ABORTED"
        )
    }

internal fun reservationCommandErrorKind(
    code: String?
): RepositoryErrorKind = when (code) {
    "UNAUTHENTICATED" -> RepositoryErrorKind.AUTHENTICATION
    "PERMISSION_DENIED" -> RepositoryErrorKind.PERMISSION
    "UNAVAILABLE", "DEADLINE_EXCEEDED", "ABORTED", "CANCELLED" -> RepositoryErrorKind.NETWORK
    "INVALID_ARGUMENT", "FAILED_PRECONDITION", "OUT_OF_RANGE", "NOT_FOUND", "ALREADY_EXISTS",
    "DATA_LOSS" -> RepositoryErrorKind.DATA
    else -> RepositoryErrorKind.UNKNOWN
}

private fun Any?.asStringKeyedMap(): Map<String, Any?>? = (this as? Map<*, *>)
    ?.entries
    ?.takeIf { entries -> entries.all { it.key is String } }
    ?.associate { (key, value) -> key as String to value }
