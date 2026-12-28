package com.example.pick_dream.ui.home.search.manualReservation

import androidx.lifecycle.LiveData
import androidx.lifecycle.MutableLiveData
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.example.pick_dream.model.Reservation
import com.example.pick_dream.repository.RepositoryResult
import com.example.pick_dream.repository.UserRepository
import com.prolificinteractive.materialcalendarview.CalendarDay
import kotlinx.coroutines.launch

class ManualReservationViewModel : ViewModel() {
    private var pendingCreate: PendingReservationCreate? = null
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
            formState = ManualReservationFormState(roomId = roomId)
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

    fun resetForm() {
        formState = ManualReservationFormState()
        pendingCreate = null
    }

    private val _isSubmitting = MutableLiveData<Boolean>()
    val isSubmitting: LiveData<Boolean> get() = _isSubmitting

    private val _createdReservation = MutableLiveData<Reservation?>()
    val createdReservation: LiveData<Reservation?> get() = _createdReservation
    
    private val _errorMessage = MutableLiveData<String?>()
    val errorMessage: LiveData<String?> get() = _errorMessage

    private val _existingReservations = MutableLiveData<List<Reservation>>()
    val existingReservations: LiveData<List<Reservation>> get() = _existingReservations

    fun loadExistingReservations(roomId: String) {
        _existingReservations.value = null
        viewModelScope.launch {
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
        _existingReservations.value
    )

    fun makeReservation(reservation: Reservation) {
        if (_isSubmitting.value == true) return
        val uid = UserRepository.getCurrentUid()
        if (uid == null) {
            _errorMessage.value = "로그인이 필요합니다."
            return
        }
        _isSubmitting.value = true
        viewModelScope.launch {
            try {
                // A committed request whose response was lost now overlaps its own slot.
                val retryId = pendingCreate?.retryId(uid, reservation)
                if (retryId == null) {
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
                if (uid != UserRepository.getCurrentUid()) {
                    _errorMessage.value = "로그인 정보를 다시 확인해주세요."
                    return@launch
                }
                val requestId = retryId ?: PendingReservationCreate(uid, reservation)
                    .also { pendingCreate = it }.requestId
                when (val result = ManualReservationRepository.createReservation(reservation, requestId)) {
                    is RepositoryResult.Success -> {
                        pendingCreate = null
                        _createdReservation.value = result.data
                    }
                    is RepositoryResult.Error -> _errorMessage.value = result.failure.userMessage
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
