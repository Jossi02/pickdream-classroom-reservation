package com.example.pick_dream.ui.home.search.manualReservation

import androidx.lifecycle.LiveData
import androidx.lifecycle.MutableLiveData
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.example.pick_dream.model.Reservation
import com.example.pick_dream.repository.RepositoryErrorKind
import com.example.pick_dream.repository.RepositoryResult
import com.example.pick_dream.repository.UserRepository
import com.prolificinteractive.materialcalendarview.CalendarDay
import kotlinx.coroutines.launch

class ManualReservationViewModel : ViewModel() {
    private var pendingCreate: PendingReservationCreate? = null
    private var slotStudentId: String? = null
    var formState = ManualReservationFormState()
        private set

    var selectedDay: CalendarDay?
        get() = formState.selectedDay
        set(value) { formState = formState.copy(selectedDay = value) }
    var startHour: Int?
        get() = formState.startHour
        set(value) { formState = formState.copy(startHour = value) }
    var startMinute: Int?
        get() = formState.startMinute
        set(value) { formState = formState.copy(startMinute = value) }
    var endHour: Int?
        get() = formState.endHour
        set(value) { formState = formState.copy(endHour = value) }
    var endMinute: Int?
        get() = formState.endMinute
        set(value) { formState = formState.copy(endMinute = value) }
    var selectedEquipments: List<String>
        get() = formState.selectedEquipments
        set(value) { formState = formState.copy(selectedEquipments = value) }

    fun beginRoom(roomId: String) {
        if (formState.roomId != roomId) {
            resetForm(roomId)
        }
    }

    fun updateDetails(
        eventName: String,
        eventDescription: String,
        eventTarget: String,
        eventParticipantsText: String
    ) {
        formState = formState.copy(
            eventName = eventName,
            eventDescription = eventDescription,
            eventTarget = eventTarget,
            eventParticipantsText = eventParticipantsText
        )
    }

    fun resetForm(roomId: String = "") {
        formState = ManualReservationFormState(roomId = roomId)
        pendingCreate = null
        clearSubmitResult()
    }

    private val _isSubmitting = MutableLiveData<Boolean>()
    val isSubmitting: LiveData<Boolean> get() = _isSubmitting

    private val _createdReservation = MutableLiveData<Reservation?>()
    val createdReservation: LiveData<Reservation?> get() = _createdReservation
    
    private val _errorMessage = MutableLiveData<String?>()
    val errorMessage: LiveData<String?> get() = _errorMessage

    private val _existingReservations = MutableLiveData<List<Reservation>?>()
    val existingReservations: LiveData<List<Reservation>?> get() = _existingReservations

    fun loadExistingReservations(roomId: String) {
        _existingReservations.value = null
        slotStudentId = null
        viewModelScope.launch {
            if (pendingCreate != null) {
                slotStudentId = runCatching { UserRepository.getCurrentStudentId() }.getOrNull()
            }
            when (val result = ManualReservationRepository.getReservationsByRoom(roomId)) {
                is RepositoryResult.Success -> _existingReservations.value = result.data
                is RepositoryResult.Error -> {
                    _errorMessage.value = result.failure.userMessage
                    _existingReservations.value = null
                }
            }
        }
    }
    fun validateSlot(
        year: Int?,
        month: Int?,
        day: Int?,
        startHour: Int?,
        startMinute: Int?,
        endHour: Int?,
        endMinute: Int?
    ): ManualReservationSlotValidation = ManualReservationValidator.validateSlot(
        year,
        month,
        day,
        startHour,
        startMinute,
        endHour,
        endMinute,
        _existingReservations.value,
        slotStudentId?.let {
            pendingCreate?.pendingSlot(
                UserRepository.getCurrentUid(), formState.reservationDetails(it), selectedEquipments
            )
        }
    )

    fun makeReservation(reservation: Reservation) {
        if (_isSubmitting.value == true) return
        val uid = UserRepository.getCurrentUid()
        if (uid == null) {
            _errorMessage.value = "로그인이 필요합니다."
            return
        }
        _isSubmitting.value = true
        val submittedForm = formState
        viewModelScope.launch {
            try {
                // A committed request whose response was lost now overlaps its own slot.
                val retry = pendingCreate?.takeIf {
                    it.retryId(uid, reservation, submittedForm.selectedEquipments) != null
                }
                if (retry == null) {
                    val existing = when (
                        val result = ManualReservationRepository.getReservationsByRoom(reservation.roomID)
                    ) {
                        is RepositoryResult.Success -> result.data
                        is RepositoryResult.Error -> {
                            _errorMessage.value = result.failure.userMessage
                            return@launch
                        }
                    }
                    val error = ManualReservationValidator.validateReservation(reservation, existing)
                    if (error != null) {
                        _errorMessage.value = error
                        return@launch
                    }
                }
                if (formState != submittedForm) return@launch
                if (uid != UserRepository.getCurrentUid()) {
                    _errorMessage.value = "로그인 정보를 다시 확인해주세요."
                    return@launch
                }
                val request = retry ?: PendingReservationCreate(uid, reservation, submittedForm.selectedEquipments)
                pendingCreate = request
                val result = ManualReservationRepository.createReservation(reservation, request.requestId)
                if (pendingCreate !== request) return@launch
                when (result) {
                    is RepositoryResult.Success -> {
                        // A later input screen must recheck the receipt before showing success.
                        if (!_createdReservation.hasActiveObservers()) return@launch
                        if (!request.confirms(UserRepository.getCurrentUid(), result.data)) {
                            _errorMessage.value = "예약 정보를 확인할 수 없습니다. 내 예약을 확인해 주세요."
                            return@launch
                        }
                        pendingCreate = null
                        _createdReservation.value = result.data
                    }
                    is RepositoryResult.Error -> {
                        val kind = result.failure.kind
                        if (kind != RepositoryErrorKind.NETWORK && kind != RepositoryErrorKind.UNKNOWN) {
                            pendingCreate = null
                        }
                        _errorMessage.value = result.failure.userMessage
                    }
                }
            } catch (e: Exception) {
                _errorMessage.value = "예약 처리 중 오류가 발생했습니다."
            } finally {
                _isSubmitting.value = false
            }
        }
    }

    fun clearSubmitResult() {
        _createdReservation.value = null
        _errorMessage.value = null
    }
}
